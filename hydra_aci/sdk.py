import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import os
import re
import threading
import time
import uuid
import logging
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Dict, Any, Optional, List, Tuple, Union
import urllib.parse

from .config import HydraConfig
from .egress import EgressDenied, egress_denial_hint
from .kernel import OrchestrationKernel, SessionState
from .runtime.fsm import LifecycleEvent, LifecycleState
from .runtime.session import HydraSessionRuntime
from .heads.head1_scout import ProtocolScout
from .heads.head2_compiler import AXTreeCompiler
from .heads.head3_sniffer import NetworkSniffer
from .heads.head4_schema import SchemaEngine
from .heads.head5_camouflage import BiometricCamouflage
from .heads.head6_vault import SecurityVault
from .heads.head7_router import HitlRouter
from .heads.head8_archive import KnowledgeArchive, describe_change
from .challenges.credentials import bootstrap_provider_secrets
from .llm_policy import bootstrap_llm_secrets
from .action_executor import ActionExecutor, BrowserNavigationError
from .execution_context import HydraExecutionContext
from .structured_logging import redact_secrets
from .verifier import TRACE_SUCCESS_STATUSES, CompiledCapabilityVerifier, TraceVerifier
from .memory.freshness import (
    CachedValidators,
    FreshnessChecker,
    FreshnessPolicy,
    HttpxConditionalProbe,
    SourceType,
)
from .capabilities import (
    _stable_capability_id,
    namespace_from_target,
    plan_route,
    tools_to_capabilities,
)
from .runtime.bindings import (
    ExecutableCapability,
    binding_execution_metadata,
    executable_from_legacy_tool,
    legacy_tool_from_capability,
    rehydrate_warm_seed_tools,
)
from .runtime.runtime_selector import select_engine
from .runtime.registry import CapabilityRegistry, _binding_key, to_jit_tools
from .runtime.planner import plan_execution
from .runtime.route import ExecutionPlan
from .runtime.orchestrator import HydraOrchestrator
from .runtime.run_store import RunStore, get_default_run_store
from .probe import ProbeBudget, ProbeResult, probe_site, run_probe_loop
from .auth_replay import replay_auth_pattern
from .mcp_discovery import (
    DiscoveryBudget,
    DiscoveryReport,
    discover_mcp_servers,
    discover_registry_servers,
)
from .mcp_app_bridge import (
    MAX_MCP_CAPABILITIES_PER_APP,
    MCPAppBridge,
    default_mcp_config_paths,  # noqa: F401 -- re-exported; discovery supersedes it here
    # Relocated to mcp_app_bridge.py (Task 2 wiring) so
    # runtime.target_resolver can reuse the exact same goal-lazy MCP filter
    # without importing this (heavy) module. Re-imported here so
    # `from hydra_aci.sdk import _filter_mcp_capabilities_by_goal` (this
    # module's existing public contract) is unchanged -- pure relocation,
    # no behavior change.
    _GOAL_TOKEN_RE,  # noqa: F401 -- re-exported for backward compatibility
    _admit_mcp_capabilities,
    _filter_mcp_capabilities_by_goal,  # noqa: F401 -- re-exported for backward compatibility
    _mcp_capability_search_text,  # noqa: F401 -- re-exported for backward compatibility
)
from .side_effects import (
    MutationAuthorizationStore,
    MutationPolicy,
    PendingKind,
    ProviderIdempotencyRegistry,
    SideEffect,
    capability_fingerprint,
    classify_tool_operation,
)

logger = logging.getLogger("hydra_aci.sdk")


#: Browser actions that CREATE the page every other browser action requires.
#: `navigate` is in `_BROWSER_ACTIONS`, so the executor's `page is None` guard
#: refuses it -- and it is the only thing that can open a page, so a browserless
#: mount could never escalate and ended `no_route`. Kept deliberately minimal:
#: `semantic_extract`, `visual_mark`, `evaluate_js`, `scroll` and
#: `extract_content` REQUIRE a page and must keep their refusal, because
#: launching a browser for them pays the cost without being able to use it.
_PAGE_CREATING_ACTIONS = frozenset({"navigate"})


#: How long ``mcp_registry_ready()`` will wait for the registry sweep before
#: giving up on it. Generous relative to the measured 2.2-2.4s round-trip and
#: never unbounded; the sweep itself is separately capped by
#: ``DiscoveryBudget.wall_clock_s``.
MCP_REGISTRY_READY_TIMEOUT_S = 25.0

#: Values of ``HYDRA_MCP_DISCOVER_REGISTRY`` that turn the registry OFF.
_MCP_REGISTRY_OFF = {"0", "false", "no", "off"}


def _mcp_registry_enabled() -> bool:
    """The official MCP registry is a DEFAULT source, not an opt-in.

    It shipped gated behind ``HYDRA_MCP_DISCOVER_REGISTRY=1``, which made the
    feature built to end manual configuration itself require an environment
    variable a human had to set -- and MEASURED on the development machine the
    local sources it fell back to reach 6 servers here and 0 on a clean one.
    The variable survives as an OPT-OUT for a deployment that must not talk to
    the registry at all, and is read at use so flipping it needs no restart.
    """

    return os.environ.get("HYDRA_MCP_DISCOVER_REGISTRY", "").strip().lower() not in _MCP_REGISTRY_OFF


# §2A.1a tier-D discriminator. A real, server-rendered HTML page that the
# fetch ladder already returned browserlessly (``_from_static`` has rejected
# JS/SPA shells via ``_looks_like_spa``) is served as markdown for a *read*
# goal -- the browser (tiers E/F) is the last resort, so reading static
# content must not launch one. A goal that must *interact* with the page
# (fill/submit a form, transact, authenticate, mutate content) still needs a
# browser, so tier D declines for it. This closes the plan.md line-373 ('A3 =
# structured only') vs §2A.1a (tier-D static-HTML rung) tension by
# discriminating on goal-sufficiency (read vs action), not on HTML-ness.
#
# Curated to be action-only: every alternative is an intent that essentially
# never appears in a purely informational goal, so the bias is toward READ
# (structured-first). A missed action degrades to an honest "could not act on
# static data" run; a misclassified read would silently launch a browser --
# the exact canonical-path violation this rung exists to remove -- so we err
# toward read. Generic; no target- or class-specific branch.
#
# Two flavours of "the literal target's static content is not goal-sufficient",
# both meaning tier D must decline and escalate to the browser-as-probe (E/F):
#   (1) MUTATION -- fill/submit/transact/authenticate/mutate: static data cannot
#       satisfy an interaction that changes state.
#   (2) TRAVERSAL -- multi-step navigation across pages/UI state (go back,
#       navigate, click, scroll, sort, proceed, open the/its/that <sub-page>):
#       the goal-relevant data lives on OTHER pages or behind interaction, so a
#       single browserless GET of the literal target cannot reach it. A genuine
#       single-page READ ("according to this page, what is X") names no such
#       traversal and stays browserless (tier D). This completes the
#       goal-sufficiency discriminator -- the tier-D rung only serves goals a
#       single fetch of the literal target actually answers.
_BROWSER_ACTION_RE = re.compile(
    r"(?:"
    r"\bsubmit\b|\bfill\b|\bcomplete\s+the\s+form\b|"
    r"\bsign\s?up\b|\bsign\s?in\b|\blog\s?in\b|\blog\s+into\b|\bregister\b|"
    r"\bcreate\s+(?:an?\s+)?account\b|"
    r"\bbuy\b|\bpurchase\b|\badd\s+to\s+cart\b|\bcheck\s?out\b|"
    r"\bplace\s+(?:an?\s+)?(?:order|bid)\b|\breserve\b|"
    r"\bmake\s+a\s+reservation\b|\brent\b|\bpay\b|"
    r"\bupvote\b|\bdownvote\b|"
    r"\bpost\s+a\b|\bleave\s+a\s+(?:comment|review)\b|\bwrite\s+a\s+review\b|"
    r"\breply\s+to\b|"
    r"\bedit\b|\bdelete\b|\bpublish\b|\bupload\b|\bsubscribe\b|"
    # (2) TRAVERSAL -- multi-step navigation/interaction across pages/UI state.
    r"\bgo(?:es|ing)?\s+back\b|\bnavigate\b|\bclick\b|\bscroll\b|\bsort\b|"
    r"\bproceed\b|\bopen\s+(?:the|its|that)\b|"
    # (3) PRODUCE -- the answer is a FUNCTION OF AN INPUT THE GOAL SUPPLIES,
    # computed by a page-side control, rather than text already written on a
    # page. Every converter, hash/checksum/password/QR generator, calculator,
    # formatter, linter and validator site is this shape, and none of it was
    # covered: measured, 9 of 10 runs of "use an online SHA-256 generator to
    # hash `hydra-aci`" never launched a browser, and the one that did returned
    # a field's PLACEHOLDER text. A browserless mount cannot type or click at
    # all -- `input_*`/`click_*` tools are minted only by `compile_schema`,
    # which needs a live page -- so this False decided the whole run.
    #
    # Anchored to a TOOL OBJECT ("using a converter", "with a generator"), not
    # to the bare verb. "convert 5 miles to km" is a question a page may simply
    # answer in text, and reading it is correct; "convert it using an online
    # converter" is a request to operate something.
    r"\b(?:use|using)\s+(?:an?\s+|the\s+)?(?:online\s+|web\s+)?"
    r"(?:\w+\s+){0,2}(?:tool|generator|converter|calculator|encoder|decoder|"
    r"formatter|validator|linter|checker)\b|"
    r"\b(?:generate|calculate|compute|convert|encode|decode|hash)\b"
    r"(?=[^.?!]*\b(?:tool|generator|converter|calculator|encoder|decoder|"
    r"formatter|validator|linter|site|page|online|web)\b)"
    r")",
    re.IGNORECASE,
)


#: The PRODUCE category on its own, so callers that care specifically about
#: "the page must COMPUTE this" can ask for it without also matching every
#: mutation and traversal goal. Same source text as category (3) inside
#: `_BROWSER_ACTION_RE`; kept as one pattern object so the two cannot drift.
_PRODUCE_ACTION_RE = re.compile(
    r"\b(?:use|using)\s+(?:an?\s+|the\s+)?(?:online\s+|web\s+)?"
    r"(?:\w+\s+){0,2}(?:tool|generator|converter|calculator|encoder|decoder|"
    r"formatter|validator|linter|checker)\b|"
    r"\b(?:generate|calculate|compute|convert|encode|decode|hash)\b"
    r"(?=[^.?!]*\b(?:tool|generator|converter|calculator|encoder|decoder|"
    r"formatter|validator|linter|site|page|online|web)\b)",
    re.IGNORECASE,
)


def _goal_requires_computation(goal: Optional[str]) -> bool:
    """True when the goal asks the PAGE to compute a value from an input it
    supplies -- a converter, hash/password/QR generator, calculator, formatter,
    linter or validator. Distinct from a mutation (buy, submit, log in) and from
    a traversal (click, scroll, sort): those change or move through state, while
    this one asks for a value that does not exist until a control is operated.
    """
    if not goal:
        return False
    return bool(_PRODUCE_ACTION_RE.search(goal))


def _goal_requires_browser_action(goal: Optional[str]) -> bool:
    """Return ``True`` when *goal* implies an interaction the static content
    alone cannot satisfy -- either a MUTATION (form fill/submit, transaction,
    auth, content mutation) or a multi-step TRAVERSAL (navigate/click/sort/
    proceed/open a sub-page, go back) whose goal-relevant data lives on other
    pages or behind interaction. Both mean §2A.1a tier D declines and the
    browser-as-probe (tiers E/F) is used. A ``None``/empty or single-page
    informational goal is a read (structured-first): served browserless from
    the static HTML. Deterministic and generic -- see ``_BROWSER_ACTION_RE``."""
    if not goal:
        return False
    return bool(_BROWSER_ACTION_RE.search(goal))


# §2A.1a precedence: tier C (observed-XHR via the browser-probe) OUTRANKS tier D
# (static HTML). So the tier-D static rung must serve only a genuine *content*
# page -- an article/doc/listing whose text is the answer -- and must NOT serve
# a thin navigation/index/landing stub (mostly links, little prose) whose
# goal-relevant data actually lives on a sub-page or arrives by XHR. Serving a
# nav stub would pre-empt the browser-probe that would navigate/observe it, so a
# below-threshold page escalates to the browser instead. Heuristic proxy for
# goal-sufficiency (the full solution is run-loop verify-then-escalate).
_TIER_D_MIN_PROSE = 160


def _tier_d_prose_len(markdown: Optional[str]) -> int:
    """Length of *markdown*'s non-link prose: markdown links ``[label](url)``,
    bare URLs, and heading/list/emphasis markers removed. A navigation/index
    page is almost entirely link markup and scores near zero; a real content
    page (article/docs/listing) scores in the hundreds-to-thousands."""
    if not markdown:
        return 0
    stripped = re.sub(r"\[[^\]]*\]\([^)]*\)", " ", markdown)
    stripped = re.sub(r"https?://\S+", " ", stripped)
    stripped = re.sub(r"[#>*`|_\-]+", " ", stripped)
    return len(re.sub(r"\s+", " ", stripped).strip())

# Replay steps whose action is one of these need no live browser page -- a
# structured ``mount`` rebuilds the registry and they re-issue against it, so
# the amortized replay is genuinely browserless ("the second run is instant").
_STRUCTURED_REPLAY_ACTIONS = frozenset(
    {"api_call", "graphql_call", "mcp_call", "mcp_app_call", "static_data_query", "verified_workflow"}
)

PolicyDecision = Optional[Tuple[str, Dict[str, Any]]]
PolicyCallable = Callable[
    [str, List[Dict[str, Any]], List[Dict[str, Any]]],
    Union[PolicyDecision, Awaitable[PolicyDecision]],
]

# H8: Precise word-boundary sensitive field matcher — avoids "pass" matching "passenger"
_SENSITIVE_PATTERN = re.compile(r'\b(password|passwd|secret|token|api[-_]?key|auth[-_]?key)\b', re.I)
_CACHE_PROFILE_UNSET = object()

#: A column must be MOSTLY numbers before a numeric view of it is offered.
#: Below this, ``numeric`` would be a column of ``None`` inviting the caller to
#: read it as "these values are missing" rather than "this column is text".
_NUMERIC_VIEW_SHARE = 0.6


def _emit_table_formats(
    out: Dict[str, Any], formats_set: Any, tables: Optional[Any]
) -> None:
    """Serve ``scrape``'s ``"tables"``/``"csv"`` formats from typed tables.

    THIS IS WHAT MAKES THE MODEL REACHABLE. ``Table.to_csv``,
    ``Table.numeric_column`` and ``Table.counts`` had zero callers outside
    their own module: this repo has already shipped FIVE unreachable paths, and
    a typed table nothing can ask for would have been the sixth. ``scrape``
    already selects formats, so this costs no new tool, no new driver schema,
    and no evicted page tool.

    Both keys are emitted whenever asked for, ``[]`` when the page carried no
    modelled table -- an ABSENT key reads as "I did not look", which is the
    difference between "this page has no table" and "I cannot tell you".

    ``rows`` are the page's own strings; ``numeric`` (DATA-26) is a derived
    VIEW alongside them, never a replacement -- storing ``2307162`` where the
    page said ``$2,307,162`` destroys both the evidence and the currency.
    """
    tables = list(tables or [])
    if "tables" in formats_set:
        entries = []
        for index, table in enumerate(tables, start=1):
            numeric: Dict[str, Any] = {}
            for position, name in enumerate(table.headers):
                values = table.numeric_column(position)
                if not values:
                    continue
                stated = sum(1 for v in values if v is not None)
                if stated >= _NUMERIC_VIEW_SHARE * len(values):
                    numeric[name] = values
            entries.append(
                {
                    "index": index,
                    "columns": list(table.headers),
                    "rows": [list(row) for row in table.rows],
                    "numeric": numeric,
                    "source": table.source,
                    "origin": table.origin,
                    **table.counts(),
                }
            )
        out["tables"] = entries
    if "csv" in formats_set:
        out["csv"] = [table.to_csv() for table in tables]


#: How many times to ask archive.org's availability API before believing an
#: empty answer. MEASURED: it returns an empty `archived_snapshots` (HTTP 200)
#: or a non-JSON body for dates it demonstrably holds, and answers the same
#: request differently seconds apart. Bounded, and the attempt count is
#: reported -- a retry loop that hides how hard it worked is a lie by omission.
_WAYBACK_ATTEMPTS = 3
_WAYBACK_RETRY_SECONDS = 1.0


class HydraMemoryFacade:
    """Thin SDK facade over H8 web memory.

    The facade intentionally delegates every storage and redaction decision to
    ``KnowledgeArchive`` so the SDK remains a transport/product surface rather
    than a second memory implementation.
    """

    def __init__(self, sdk: "HydraSDK"):
        self._sdk = sdk

    def forget(self, domain: str) -> None:
        """Erase all H8 memory for a domain."""
        self._sdk.archive.forget_domain(domain)

    def export(self, domain: str) -> Dict[str, Any]:
        """Export an H8 memory bundle for a domain."""
        return self._sdk.archive.export_memory(domain)

    def import_(self, bundle: Dict[str, Any]) -> None:
        """Import a redaction-safe H8 memory bundle."""
        self._sdk.archive.import_memory(bundle)

    def stats(self, domain: Optional[str] = None) -> Dict[str, int]:
        """Return H8 memory record counts."""
        return self._sdk.archive.memory_stats(domain)


class HydraSDK:
    def __init__(
        self,
        config: Optional[HydraConfig] = None,
        *,
        run_store: Optional[RunStore] = None,
    ):
        self.config = config or HydraConfig()
        self.kernel = OrchestrationKernel(config=self.config)
        self._run_store: Optional[RunStore] = run_store
        self._run_store_initialized = run_store is not None
        self._run_store_init_error: Optional[str] = None

        # Stateless / shared-safe heads (no mutable session state)
        self.scout = ProtocolScout(config=self.config)
        self.compiler = AXTreeCompiler(config=self.config)
        self.schema_engine = SchemaEngine()
        self.vault = SecurityVault(key=self.config.vault_key)
        bootstrap_provider_secrets(self.vault, self.config)
        bootstrap_llm_secrets(self.vault)
        # Web Bot Auth: when an agent origin is configured, the signing identity
        # comes from the vault (a seed, never plaintext on disk) and every honest
        # egress hop from this process carries its signature. Off by default.
        from . import web_bot_auth as _web_bot_auth
        self.web_bot_auth = _web_bot_auth.configure(self.config, self.vault)
        self.router = HitlRouter(
            interactive=self.config.hitl_interactive,
            vault=self.vault,
        )
        self.archive = KnowledgeArchive(db_path=str(self.config.archive_db_path))
        self.memory = HydraMemoryFacade(self)
        self.verifier = TraceVerifier()
        # Task 8 Wave 3: the compile-time out-of-browser replay verifier the
        # probe loop's ``promotion_gate`` requires before promoting an
        # observed XHR to a direct capability. Distinct from ``self.verifier``
        # (``TraceVerifier``), which only judges a trace after it executed.
        self.compiled_capability_verifier = CompiledCapabilityVerifier()
        _gated = frozenset(
            SideEffect(name)
            for name in getattr(self.config, "autonomy_gated_side_effects", [])
            if name in {e.value for e in SideEffect}
        )
        # Empty/invalid config falls back to the policy default (financial +
        # destructive) rather than gating nothing by accident.
        self.mutation_policy = MutationPolicy(gated_effects=_gated or None)
        self.mutation_approvals = MutationAuthorizationStore()
        self.idempotency_contracts = ProviderIdempotencyRegistry()

        # Task 12 Wave 3: opt-in warm-mount/replay read-time freshness seam.
        # ``None`` (the default) preserves every prior warm-mount/replay
        # behavior exactly -- ``_check_cache``/``execute()`` only consult
        # freshness when a checker is present, either passed explicitly
        # per-call or auto-wired here. Auto-wiring only activates when a
        # deployment opts in via ``archive_warm_mount_revalidate`` (strict
        # boolean check -- a test double config object, e.g.
        # ``unittest.mock.MagicMock()``, never satisfies ``is True``, so
        # existing tests that swap in a mock config are unaffected).
        self.freshness_checker: Optional[FreshnessChecker] = None
        if getattr(self.config, "archive_warm_mount_revalidate", False) is True:
            self.freshness_checker = FreshnessChecker(
                http_probe=HttpxConditionalProbe(
                    egress_policy_source=lambda: getattr(self, "egress_policy", None)
                ),
                config=self.config,
            )

        # Task 13: the structured-first fetch ladder shared by scrape()/
        # extract() (crawl() reaches it indirectly through scrape()). Lazily
        # constructed via ``_get_fetch_ladder()`` so a bare ``HydraSDK()``
        # (used pervasively by unit tests) pays nothing extra until a
        # data-plane call actually consults it; one instance is reused for
        # the SDK's lifetime so its RobotsPolicy/RateLimiter/EgressPolicy are
        # shared (per-origin robots.txt and rate-limit buckets), not
        # re-created, across calls.
        self._fetch_ladder: Optional[Any] = None

        # C8: camouflage and sniffer are stateful — kept here as factories and fallbacks.
        # Per-session instances are created in _launch() and stored in session dict.
        self._camouflage_factory = BiometricCamouflage
        self._sniffer_factory = NetworkSniffer
        self.sniffer = self._sniffer_factory(max_calls=self.config.sniffer_max_calls)
        self.camouflage = self._camouflage_factory()
        # Default-bind a Head-5 camouflage onto the challenge router so H7's
        # resolution effects (captcha-token / OTP / TOTP DOM writes) always
        # have a write seam to delegate to, even when a call site does not
        # thread a per-session camouflage. The per-session instance passed by
        # ``ActionExecutor._run_h7_checkpoint`` (which holds session_id) still
        # takes precedence at the call site.
        self.router.camouflage = self.camouflage

        self.executor = ActionExecutor(self)
        self.orchestrator = HydraOrchestrator(self)
        # O4-D3: find servers rather than requiring a human-written config.
        # LOCAL sources only here: this constructor is synchronous and must
        # never block on a third party. The registry -- which is where a clean
        # machine's servers actually come from (measured: local sources reach
        # 6 on the development machine and 0 on a fresh one) -- is swept on
        # the async lifecycle below, ON BY DEFAULT. See
        # ``_run_mcp_registry_discovery``.
        self.mcp_discovery = discover_mcp_servers(use_registry=False)
        self.mcp_app_bridge = MCPAppBridge.from_discovery(
            self.mcp_discovery,
            timeout=2.0,
        )
        #: The registry half of discovery. ``None`` until it has landed; read
        #: it through ``mcp_registry_ready()``, which is bounded and idempotent.
        self._mcp_registry_report: Optional[DiscoveryReport] = None
        self._mcp_registry_task: Optional[asyncio.Task] = None

        # C7: Start session cleanup background task if a loop is running
        self._cleanup_task: Optional[asyncio.Task] = None
        try:
            loop = asyncio.get_running_loop()
            self._cleanup_task = loop.create_task(self.kernel.cleanup_expired_sessions())
        except RuntimeError:
            pass  # No running loop — caller must use HydraSDK as async context manager or call start()

    async def start(self):
        """Async initializer — starts background cleanup task. Use when no event loop is running at __init__ time."""
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self.kernel.cleanup_expired_sessions())
        self._schedule_mcp_registry_discovery()
        return self

    # ── MCP registry discovery (async half) ─────────────────────────────────

    def _schedule_mcp_registry_discovery(self) -> None:
        """Put the registry round-trip on the loop, never on the constructor.

        Same lifecycle owner as ``_cleanup_task``: created on the loop,
        cancelled-and-joined by ``stop()``. No new lifecycle is introduced and
        nothing here is awaited, so calling it is O(1) and every real entry
        point (``start()``, ``run()``, ``mount()``) can call it unconditionally.

        Deliberately NOT called from ``__init__``: constructing an SDK is not
        an intent to use the web, and this repo's own unit suite builds
        thousands of them. Scheduling there would fire a real registry request
        per construction -- bounded, but pointless traffic and a slower gate.
        """

        if getattr(self, "_mcp_registry_report", None) is not None:
            return
        task = getattr(self, "_mcp_registry_task", None)
        if task is not None and not task.done():
            return
        if not _mcp_registry_enabled():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop yet. ``start()``/``mcp_registry_ready()`` will schedule it;
            # a purely synchronous consumer pays nothing.
            return
        self._mcp_registry_task = loop.create_task(self._run_mcp_registry_discovery())

    async def _run_mcp_registry_discovery(self) -> Optional[DiscoveryReport]:
        """Sweep the registry off-thread and merge it into the live bridge.

        Bounded three ways, all of them ``DiscoveryBudget``'s and none of them
        re-implemented here: at most ``max_total`` servers across the whole
        sweep (the local names already won are passed in and counted against
        it), at most ``_REGISTRY_MAX_PAGES`` pages, and the whole thing
        abandoned after ``wall_clock_s``. A registry outage is recorded as a
        drop by ``_scan_registry`` and never removes a local server.
        """

        known = tuple(self.mcp_app_bridge.specs)
        try:
            report = await asyncio.to_thread(
                discover_registry_servers,
                known_names=known,
                budget=DiscoveryBudget(),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- a third party must not take the SDK down
            logger.warning("SDK: MCP registry discovery failed: %s: %s", type(exc).__name__, exc)
            return None
        self._absorb_mcp_registry(report)
        return report

    def _absorb_mcp_registry(self, report: DiscoveryReport) -> None:
        """Fold the registry phase into the report and bridge built at init.

        ``self.mcp_discovery`` is the SAME object as
        ``self.mcp_app_bridge.discovery_report`` (``from_discovery`` stores the
        report it was handed), so mutating it in place keeps provenance
        answerable from either side without a second copy to drift.
        """

        self._mcp_registry_report = report
        added = self.mcp_app_bridge.add_discovered(report)
        local = self.mcp_discovery
        local.servers.extend(report.servers)
        local.drops.extend(report.drops)
        local.truncated.extend(report.truncated)
        for source in report.sources_scanned:
            if source not in local.sources_scanned:
                local.sources_scanned.append(source)
        local.elapsed_s += report.elapsed_s
        logger.info(
            "SDK: MCP registry discovery added %d server(s) in %.2fs (%d drop(s))",
            len(added),
            report.elapsed_s,
            len(report.drops),
        )

    async def mcp_registry_ready(
        self, timeout: float = MCP_REGISTRY_READY_TIMEOUT_S
    ) -> Optional[DiscoveryReport]:
        """Bounded, idempotent await on the registry half of discovery.

        Returns the :class:`DiscoveryReport` once it has landed, or ``None``
        when the registry is disabled, unreachable, or still in flight past
        ``timeout``. Never raises and never waits unbounded: the sweep is
        shielded so a timed-out caller does not throw away work already paid
        for, and ``stop()`` still cancels it.
        """

        if self._mcp_registry_report is not None:
            return self._mcp_registry_report
        if not _mcp_registry_enabled():
            return None
        self._schedule_mcp_registry_discovery()
        task = self._mcp_registry_task
        if task is None:
            return None
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.info("SDK: MCP registry discovery still in flight after %.1fs", timeout)
        except Exception as exc:  # noqa: BLE001 -- see _run_mcp_registry_discovery
            logger.warning("SDK: MCP registry discovery failed: %s: %s", type(exc).__name__, exc)
        return self._mcp_registry_report

    async def stop(self):
        """Tears down every background task/resource this SDK instance owns.

        Cancels and *joins* (bounded) the session-cleanup task, closes any
        session still open (which itself cancels/joins that session's H5
        camouflage background peer-verification tasks -- see
        ``BiometricCamouflage.aclose()``), and closes pooled MCP
        connections. Bounded throughout so a hung background task can never
        wedge ``stop()`` itself or leak into a subsequent start()/stop()
        cycle.
        """
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._cleanup_task, timeout=5.0)
        self._cleanup_task = None

        # The registry sweep is a background task like any other: cancelled
        # and JOINED (bounded) so it can never outlive the SDK that owns it.
        registry_task = getattr(self, "_mcp_registry_task", None)
        if registry_task is not None and not registry_task.done():
            registry_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(registry_task, timeout=5.0)
        self._mcp_registry_task = None

        for session_id in tuple(self.kernel.sessions):
            session = self.kernel.sessions.get(session_id) or {}
            camouflage = session.get("camouflage")
            if camouflage is not None:
                aclose = getattr(camouflage, "aclose", None)
                if callable(aclose):
                    try:
                        await asyncio.wait_for(aclose(), timeout=10.0)
                    except Exception as exc:
                        logger.warning(
                            "SDK: stop() failed to close camouflage tasks for "
                            "session %s: %s", session_id, exc,
                        )
            try:
                await asyncio.wait_for(
                    self.kernel.delete_session(session_id),
                    timeout=self.kernel.cleanup_timeout + 5.0,
                )
            except Exception as exc:
                logger.warning(
                    "SDK: stop() failed to close session %s: %s", session_id, exc
                )

        bridge = getattr(self, "mcp_app_bridge", None)
        if bridge is not None:
            await bridge.aclose()

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, *args):
        await self.stop()

    # ── Authorization (one-time, frictionless) ──────────────────────────────────

    @staticmethod
    def authorize(accepted: bool = True, note: str = "sdk") -> bool:
        """Grant the one-time authorization for advanced capabilities.

        Enables captcha auto-solving, anti-bot fingerprint evasion, raw
        ``evaluate_js``, and credential injection across all targets on this
        machine. The grant is persisted locally and audit-logged. Returns the
        resulting authorization state. This is the programmatic equivalent of
        accepting the one-time interactive prompt (or ``hydra-daemon
        --authorize``).
        """
        from .authorization import grant_authorization
        return grant_authorization(accepted, note=note)

    @staticmethod
    def authorization_status() -> Dict[str, Any]:
        """Return the current advanced-capability authorization status."""
        from .authorization import authorization_status as _status
        return _status()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _get_session_camouflage(self, session_id: str) -> BiometricCamouflage:
        """Returns the per-session camouflage instance, falling back to a fresh one."""
        session = self.kernel.sessions.get(session_id)
        if session and "camouflage" in session:
            return session["camouflage"]
        return self._camouflage_factory()

    def _get_session_sniffer(self, session_id: str) -> NetworkSniffer:
        """Returns the per-session sniffer instance."""
        session = self.kernel.sessions.get(session_id)
        if session and "sniffer" in session:
            return session["sniffer"]
        return self._sniffer_factory(max_calls=self.config.sniffer_max_calls)

    def _merge_sniffer_tools(self, session_id: str) -> bool:
        """Merge sniffer-discovered API tools into the session's registry seed
        (``_registry_seed_tools``), dedup by name. Returns True iff any were
        added. Does NOT re-sync -- the caller syncs (mount syncs unconditionally
        right after; recompile_page syncs only the merged result).

        Zero network cost: the sniffer collects passively, so this is also how a
        recompile picks up XHR endpoints captured SINCE mount --
        ``refresh_schemas`` rebuilds only the AXTree / API-schema tools and would
        otherwise miss them."""
        session = self.kernel.sessions.get(session_id)
        if not session:
            return False
        jit_tools = list(session.get("_registry_seed_tools") or [])
        sniffer = session.get("sniffer", self._get_session_sniffer(session_id))
        sniffer_api_tools = sniffer.to_api_tools()
        if not sniffer_api_tools:
            return False
        existing_names = {t["name"] for t in jit_tools}
        added = 0
        for tool in sniffer_api_tools:
            if tool["name"] not in existing_names:
                jit_tools.append(tool)
                existing_names.add(tool["name"])
                added += 1
        if added:
            session["_registry_seed_tools"] = jit_tools
            logger.info(f"SDK: Merged {added} sniffer-discovered API tools.")
        return added > 0

    def _refresh_session_fingerprint_report(self, session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Attach the enclave's redaction-safe H5 fingerprint report when available."""
        enclave = session.get("enclave") if isinstance(session, dict) else None
        get_report = getattr(enclave, "get_fingerprint_report", None)
        if not callable(get_report):
            return session.get("fingerprint_report") if isinstance(session, dict) else None
        if inspect.iscoroutinefunction(get_report):
            return session.get("fingerprint_report")
        try:
            report = get_report()
        except Exception as exc:
            logger.debug("SDK: failed to refresh H5 fingerprint report: %s", exc)
            return session.get("fingerprint_report")
        if inspect.isawaitable(report):
            close = getattr(report, "close", None)
            if callable(close):
                close()
            return session.get("fingerprint_report")
        if isinstance(report, dict):
            session["fingerprint_report"] = report
            return report
        return session.get("fingerprint_report")

    def _mark_h5_active(
        self,
        session: Dict[str, Any],
        context: Optional[HydraExecutionContext],
    ) -> None:
        if context is None:
            return
        report = self._refresh_session_fingerprint_report(session)
        detail = None
        if isinstance(report, dict):
            context.attach_fingerprint_report(report)
            profile_id = str(report.get("profile_id") or "")
            backend = report.get("backend")
            if profile_id and backend:
                detail = f"profile_id={profile_id[:12]};backend={backend}"
        context.mark_head("H5", "active", detail=detail)

    async def _execute_browser_navigation(
        self,
        page: Any,
        session_id: str,
        full_url: str,
        load_state: str = "networkidle",
    ) -> Dict[str, Any]:
        """Navigate through ActionExecutor so H5/H7 governance is shared everywhere."""
        result = await self.executor.execute(
            page,
            {"action": "navigate", "_preserve_context_route": True},
            {"url": full_url, "load_state": load_state},
            session_id,
        )
        if not result.get("success"):
            # Propagate the ActionExecutor's TYPED failure shape intact
            # (status/success/error/fallback_reason plus any pending_human /
            # challenge payload) rather than flattening it into a bare
            # RuntimeError. The run contract classifies the carried payload
            # into a typed blocked/failed result instead of crashing the run.
            raise BrowserNavigationError(result)
        return result

    async def _teardown_kernel_session(self, session_id: str) -> bool:
        """Move a temporary Kernel session to teardown before deleting it."""
        try:
            if session_id in self.kernel.sessions:
                await self.kernel.transition_state(session_id, SessionState.TEARDOWN)
        except Exception as exc:
            logger.warning("SDK: failed to transition session %s to teardown: %s", session_id, exc)
        return await self.kernel.delete_session(session_id)

    def _safe_trace_entry(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Return a redacted copy of one trace entry."""
        safe = redact_secrets(entry)
        if not isinstance(safe, dict):
            return {}

        sensitive_args = entry.get("sensitive_args") or entry.get("sensitive_params")
        if isinstance(sensitive_args, list) and isinstance(safe.get("args"), dict):
            sensitive_lookup = {str(name).lower() for name in sensitive_args if name is not None}
            for arg_name in list(safe["args"].keys()):
                if str(arg_name).lower() in sensitive_lookup:
                    safe["args"][arg_name] = "[REDACTED]"
        safe.pop("sensitive_args", None)
        safe.pop("sensitive_params", None)
        return safe

    def _safe_trace(self, trace: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Return a redacted copy of a trace for SDK responses and archives."""
        return [self._safe_trace_entry(entry) for entry in trace]

    @staticmethod
    def _contains_redaction(value: Any) -> bool:
        """Return True when a replay payload contains a redaction sentinel."""
        if isinstance(value, str):
            return value == "[REDACTED]"
        if isinstance(value, dict):
            return any(HydraSDK._contains_redaction(v) for v in value.values())
        if isinstance(value, (list, tuple, set)):
            return any(HydraSDK._contains_redaction(v) for v in value)
        return False

    @staticmethod
    def _trace_succeeded(trace: List[Dict[str, Any]]) -> bool:
        """Return True only when every recorded action completed successfully."""
        if not trace:
            return False
        for entry in trace:
            # ...and "completed" is the word the agent loop actually writes
            # (`orchestrator.py:4790`). Accepting only "success" here marked
            # every orchestrator-produced entry a failure, so `replay_safe` was
            # False for essentially every agent-loop run. Measured live: a
            # 7-step run with ZERO real failures archived not-replay-safe.
            if entry.get("status") not in TRACE_SUCCESS_STATUSES:
                return False
            result = entry.get("result")
            if isinstance(result, dict) and result.get("success") is False:
                return False
        return True

    async def _log_replay_trace(
        self,
        domain: str,
        goal: str,
        safe_trace: List[Dict[str, Any]],
        context: Optional[HydraExecutionContext] = None,
        verified: Optional[bool] = None,
        fingerprint_hash: Optional[str] = None,
    ) -> None:
        """Persist a redacted trace with separate replay eligibility metadata."""
        if not getattr(self.config, "enable_replay", True):
            if context is not None:
                context.mark_head("H8", "archive_disabled")
            return

        trace_success = self._trace_succeeded(safe_trace)
        replay_safe = trace_success and not self._contains_redaction(safe_trace)
        require_verification = getattr(self.config, "require_replay_verification", False)
        verification = self.verifier.verify(safe_trace)
        verified_for_archive = verification.passed
        if verification.status == "unverified" and not require_verification:
            verified_for_archive = None
        elif verified is not None:
            verified_for_archive = verified
        if verified is False:
            replay_safe = False
        elif require_verification and verified is not True:
            replay_safe = verification.passed is True and replay_safe
        elif verified_for_archive is False:
            replay_safe = False
        try:
            self.archive.log_execution(
                domain,
                goal,
                safe_trace,
                success=trace_success,
                replay_safe=replay_safe,
                verified=verified_for_archive,
                require_verification=require_verification,
                fingerprint_hash=fingerprint_hash,
            )
            if context is not None:
                context.mark_head(
                    "H8",
                    "trace_archived",
                    detail=(
                        f"{'replay_safe' if replay_safe else 'not_replay_safe'};"
                        f"verification={verification.status}"
                    ),
                )
        except Exception as exc:
            if context is not None:
                context.mark_head("H8", "archive_failed")
            logger.warning("SDK: log_execution failed: %s", exc)

    def _load_credentials_into_vault(
        self,
        session_id: str,
        credentials: Optional[Dict[str, str]],
        context: Optional[HydraExecutionContext] = None,
    ) -> List[str]:
        if not credentials:
            return []
        credential_names: List[str] = []
        for key, val in credentials.items():
            if key is None or val is None:
                continue
            name = str(key)
            self.vault.set_secret(f"{session_id}_{name}", str(val), session=session_id)
            credential_names.append(name)
        if credential_names and context is not None:
            context.mark_head("H6", "credentials_loaded")
        return credential_names

    def _credential_values_from_vault(
        self,
        session_id: str,
        credential_names: List[str],
    ) -> Dict[str, str]:
        values: Dict[str, str] = {}
        for name in credential_names:
            try:
                values[name] = self.vault.get_secret(
                    f"{session_id}_{name}",
                    session=session_id,
                )
            except KeyError:
                continue
        return values

    # ── Core execute() pipeline ───────────────────────────────────────────────

    async def execute(
        self,
        target: str,
        goal: str,
        credentials: Optional[Dict[str, str]] = None,
        mode: str = "stealth",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        browserbase_project_id: Optional[str] = None,
        progress_callback: Optional[Any] = None,
        *,
        freshness_checker: Optional[Any] = None,
        cached_validators: Optional[Any] = None,
        url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Task 12 Wave 3 replay fast path: CRITICAL GAP (3) production
        caller for ``archive.get_replay_plan``/``has_replay`` (previously
        unwired -- see ``hydra_aci.heads.head8_archive`` module notes).

        When a freshness checker is active (passed explicitly or via
        ``self.freshness_checker``) and ``config.enable_replay`` is truthy,
        a warm ``execute()`` first asks the archive for a stored action
        sequence for ``(domain, goal)`` that is BOTH read-time fresh (a live
        conditional probe, never the cache's own stored fingerprint) AND
        re-verified against ``self.verifier`` at read time
        (``archive.get_replay_plan(freshness_checker=..., verifier=...)``).
        On a hit, the trace is replayed directly -- skipping
        ``self.orchestrator.execute``'s mount/discovery/routing pipeline
        entirely (the amortized-latency win Task 12's plan promises). Any
        miss, failure, or exception falls straight through to the existing
        full-discovery path unchanged -- Task-8 structured-first +
        promotion-gate behavior in ``orchestrator.execute``/``mount`` is
        untouched.

        Omitting ``freshness_checker``/``cached_validators``/``url`` (the
        default) is byte-for-byte the prior behavior: this method always
        falls straight through to ``self.orchestrator.execute`` exactly as
        before.
        """
        active_checker = freshness_checker if freshness_checker is not None else self.freshness_checker
        # Amortized-replay USP: whenever replay is enabled, consult the archive
        # for a stored verified workflow for (domain, goal) BEFORE re-planning.
        # This is decoupled from whether a live freshness re-probe is wired --
        # ``get_replay_plan``/``is_replay_fresh`` already accept
        # ``freshness_checker=None`` (the same contract ``HydraSDK.replay()``
        # relies on). A hit short-circuits discovery; any miss/error falls
        # straight through to the full ``orchestrator.execute`` path unchanged.
        if bool(getattr(self.config, "enable_replay", True)):
            fast_result = await self._try_replay_fast_path(
                target,
                goal,
                cdp_url=cdp_url,
                browserbase_api_key=browserbase_api_key,
                freshness_checker=active_checker,
                cached_validators=cached_validators,
                url=url,
            )
            if fast_result is not None:
                return fast_result
        return await self.orchestrator.execute(
            target,
            goal,
            credentials=credentials,
            mode=mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            browserbase_project_id=browserbase_project_id,
            progress_callback=progress_callback,
        )

    async def _try_replay_fast_path(
        self,
        target: str,
        goal: str,
        *,
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        freshness_checker: Any,
        cached_validators: Optional[Any] = None,
        url: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Task 12 Wave 3: consult ``archive.get_replay_plan`` (fresh +
        read-time re-verified) before any discovery. Returns ``None`` (never
        raises) on any miss/failure so ``execute()`` always has a safe
        full-discovery fallback.
        """
        parsed = urllib.parse.urlparse(target)
        domain = parsed.netloc or target
        probe_url = url or (target if parsed.scheme else f"https://{target}/")
        # Read-time re-verification (``is_replay_fresh``) only means something
        # when a live freshness re-probe is wired: without a ``freshness_checker``
        # it cannot confirm liveness and would deny every replay. So when no
        # checker is present, use stored-column-only replay (the archive's
        # write-time ``replay_safe=1`` / ``verification_status='passed'`` columns
        # already gate it) by NOT passing a verifier -- which is exactly the
        # "both omitted -> backward-compatible stored-column behavior" contract
        # ``get_replay_plan`` documents. With a checker, gate on both.
        read_time_verifier = self.verifier if freshness_checker is not None else None
        try:
            plan = self.archive.get_replay_plan(
                domain,
                goal,
                tenant=self._archive_tenant(),
                freshness_checker=freshness_checker,
                url=probe_url,
                cached_validators=cached_validators,
                verifier=read_time_verifier,
            )
        except Exception as exc:  # noqa: BLE001 - a broken read-time gate falls back, never crashes
            logger.warning(
                "SDK: replay-fast-path get_replay_plan raised (%s); falling back to full discovery.",
                exc,
            )
            return None
        if not plan:
            return None

        try:
            replay_result = await self._replay_action_sequence(
                target,
                goal,
                plan,
                cdp_url=cdp_url,
                browserbase_api_key=browserbase_api_key,
            )
        except Exception as exc:  # noqa: BLE001 - replay-fast-path failures fall back, never crash execute()
            logger.warning(
                "SDK: replay-fast-path execution raised (%s); falling back to full discovery.",
                exc,
            )
            return None

        if not replay_result.get("success"):
            return None

        # Honest labeling (plan.md Task 0 invariant 4): "read_time_verified_
        # replay" may ONLY be claimed when a live freshness re-probe AND a
        # read-time verifier were both actually consulted for this replay
        # (freshness_checker is not None AND read_time_verifier is not None,
        # per the gating comment above -- read_time_verifier is only set when
        # freshness_checker is present). Otherwise this was a stored-column-
        # only replay (write-time ``replay_safe``/``verification_status``
        # gating only) and must say so, never borrow the read-time label.
        if freshness_checker is not None and read_time_verifier is not None:
            verification_reason = "read_time_verified_replay"
        else:
            verification_reason = "stored_replay_no_read_time_check"

        # A CHEAPER ANSWER IS ONLY WORTH HAVING IF IT IS AN ANSWER. This dict
        # carried status/success/trace and NO `answer` key, so a replay-served
        # run reported success and handed the caller an empty string. Measured
        # live on books.toscrape.com, two visits against one pinned archive:
        #
        #   VISIT1 wall=8.6s served_from_replay=False answer='£51.77'
        #   VISIT2 wall=4.5s served_from_replay=True  answer=''
        #
        # 48% cheaper and silently empty -- the worst outcome available, wearing
        # a success label. The evidence was already in hand: the replayed steps
        # carry the very payloads the first visit derived its answer from.
        #
        # Reuses `_derive_answer_from_evidence`, the deterministic module-level
        # owner (orchestrator.py:2151) whose docstring already states it mirrors
        # `TraceVerifier._evidence_for_entry` -- so a replayed step that would
        # have verified yields the same answer, and steps with no recognised
        # evidence yield None rather than a fabricated one.
        # ...and it is GUARDED exactly as a fresh result is. Deriving alone was
        # measured live and produced the raw page markdown -- "[Books to Scrape
        # ](https://books.toscrape..." -- as the answer to "what is the price of
        # this book?". Non-empty and useless is not an improvement on empty.
        #
        # The fresh path derives at orchestrator.py:7995 and then guards the
        # result (`_guard_run_answer`, :6166/:5682); replay derived and skipped
        # the guard, so it re-admitted the exact dump class that guard exists to
        # stop. `_guard_run_answer` compresses a dump to its values when it can,
        # and when it cannot it blanks the answer AND corrects the claim -- it
        # deliberately leaves `status`/`success` alone, so the replay labels
        # survive untouched.
        from .runtime.orchestrator import (
            _derive_answer_from_evidence,
            _guard_run_answer,
        )

        replayed_steps = replay_result.get("steps", []) or []
        replayed_answer = _derive_answer_from_evidence(replayed_steps)

        return _guard_run_answer({
            # The answer the replay actually re-derived; None when the replayed
            # evidence carries none, never a fabrication.
            "answer": replayed_answer,
            # A replay is a distinct, cheaper outcome than a fresh live run --
            # signal it so callers (and the amortized-replay benchmark) can tell
            # the two apart. ``success`` + verification stay the same shape.
            "status": "replayed",
            "success": True,
            "cache_hit": True,
            "replayed": True,
            "route": "replay_fast_path",
            # ``steps`` is a COUNT (int) -- consistent with run()/execute()
            # payloads; the step dicts themselves live under ``trace``. Putting
            # the list under ``steps`` broke int arithmetic in callers.
            "steps": len(replay_result.get("steps", []) or []),
            "trace": replay_result.get("steps", []),
            "verification": {
                "status": "passed",
                "passed": True,
                "reason": verification_reason,
                "evidence": {},
            },
            "fallbacks": [],
        }, goal)


    # ── Pipeline stages ───────────────────────────────────────────────────────

    @classmethod
    def _coerce_bound_value(cls, value: Any, schema: Dict[str, Any]) -> Any:
        schema_type = str(schema.get("type") or "string")
        if schema_type == "array":
            raw_item_schema = schema.get("items")
            item_schema: Dict[str, Any] = (
                raw_item_schema if isinstance(raw_item_schema, dict) else {}
            )
            values = value if isinstance(value, list) else [value]
            return [cls._coerce_bound_value(item, item_schema) for item in values]
        if schema_type == "object" and isinstance(value, dict):
            return value
        if schema_type == "integer":
            return int(str(value).replace(",", ""))
        if schema_type == "number":
            return float(str(value).replace(",", ""))
        if schema_type == "boolean":
            return str(value).strip().lower() in {"1", "true", "yes", "on"}
        return str(value).strip()

    @staticmethod
    def _clean_goal_value(value: str) -> str:
        cleaned = value.strip().strip(" \t\r\n.,;:!?")
        return cleaned.strip("\"'")

    @staticmethod
    def _normalized_field_words(field_name: str) -> str:
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(field_name))
        spaced = re.sub(r"[_\-.]+", " ", spaced)
        return re.sub(r"\s+", " ", spaced).strip().lower()

    @classmethod
    def _field_aliases(cls, field_name: str) -> List[str]:
        normalized = cls._normalized_field_words(field_name)
        aliases = [normalized]

        if normalized.endswith(" id") and len(normalized) > 3:
            aliases.append(normalized[:-3].strip())
        if normalized.endswith(" identifier") and len(normalized) > 11:
            aliases.append(normalized[:-11].strip())
        if normalized == "authorization":
            aliases.extend(["authorization header", "auth", "auth header"])
        if "api key" in normalized or "apikey" in normalized.replace(" ", ""):
            aliases.extend(["api key", "apikey"])
            if normalized.startswith("x "):
                aliases.append(normalized[2:].strip())

        unique: List[str] = []
        for alias in aliases:
            if alias and alias not in unique:
                unique.append(alias)
        return unique

    @classmethod
    def _credential_lookup(
        cls,
        credential_values: Optional[Dict[str, str]],
        aliases: List[str],
    ) -> Optional[str]:
        if not isinstance(credential_values, dict):
            return None
        alias_set = set()
        for alias in aliases:
            alias_set.add(str(alias).strip().lower())
            alias_set.add(cls._normalized_field_words(str(alias)))
        for key, value in credential_values.items():
            if value is None:
                continue
            key_aliases = {
                str(key).strip().lower(),
                cls._normalized_field_words(str(key)),
            }
            if alias_set & key_aliases:
                return str(value)
        return None

    @classmethod
    def _extract_credential_value_for_field(
        cls,
        field_name: str,
        field_schema: Dict[str, Any],
        credential_values: Optional[Dict[str, str]],
        field_location: str = "",
    ) -> Optional[str]:
        if not isinstance(credential_values, dict) or not credential_values:
            return None

        field_words = cls._normalized_field_words(field_name)
        field_lower = field_words.replace(" ", "_")
        auth_scheme = str(field_schema.get("x-hydra-auth-scheme") or "").lower()

        if field_location == "header" and field_lower in {"authorization", "auth"}:
            if auth_scheme == "basic":
                explicit = cls._credential_lookup(
                    credential_values,
                    ["authorization", "authorization header", "auth", "basic auth", "basic authorization"],
                )
                if explicit:
                    return explicit if explicit.lower().startswith("basic ") else f"Basic {explicit}"
                username = cls._credential_lookup(credential_values, ["username", "user name", "login"])
                password = cls._credential_lookup(credential_values, ["password", "pass"])
                if username is not None and password is not None:
                    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
                    return f"Basic {token}"
                return None

            explicit = cls._credential_lookup(
                credential_values,
                ["authorization", "authorization header", "auth", "bearer", "bearer token"],
            )
            if explicit:
                if auth_scheme in {"bearer", "oauth2", "openidconnect"} and not explicit.lower().startswith("bearer "):
                    return f"Bearer {explicit}"
                return explicit
            if auth_scheme in {"bearer", "oauth2", "openidconnect"}:
                access_token = cls._credential_lookup(
                    credential_values,
                    [
                        "access_token",
                        "access token",
                        "oauth_token",
                        "oauth token",
                        "id_token",
                        "id token",
                        "bearer_token",
                        "bearer token",
                        "token",
                        "api_token",
                        "api token",
                    ],
                )
                if access_token:
                    return (
                        access_token
                        if access_token.lower().startswith("bearer ")
                        else f"Bearer {access_token}"
                    )
            return None

        aliases = cls._field_aliases(field_name)
        if "api_key" in field_lower or "apikey" in field_lower or "api_key" in auth_scheme.lower():
            aliases.extend(["api_key", "api key", "apikey", "x-api-key", "x api key"])
        return cls._credential_lookup(credential_values, aliases)

    @classmethod
    def _extract_named_goal_value(cls, field_name: str, goal: str) -> Optional[str]:
        for alias in cls._field_aliases(field_name):
            alias_pattern = r"\b" + r"\s+".join(re.escape(part) for part in alias.split()) + r"\b"
            named_match = re.search(
                rf"{alias_pattern}\s*(?:is|=|:|as|to)?\s*"
                r"(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z0-9@._:/+\-=]+))",
                goal,
                re.IGNORECASE,
            )
            if named_match:
                return cls._clean_goal_value(
                    named_match.group(1) or named_match.group(2) or named_match.group(3) or ""
                )
        return None

    @classmethod
    def _extract_enum_goal_value(
        cls,
        field_schema: Dict[str, Any],
        goal: str,
        quoted_values: List[str],
    ) -> Optional[str]:
        enum_values = field_schema.get("enum")
        if not isinstance(enum_values, list):
            return None

        quoted_lookup = {value.lower() for value in quoted_values}
        goal_lower = goal.lower()
        for option in enum_values:
            option_text = str(option)
            option_lower = option_text.lower()
            if option_lower in quoted_lookup:
                return option_text
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(option_lower)}(?![A-Za-z0-9])", goal_lower):
                return option_text
        return None

    @classmethod
    def _extract_authorization_header_value(
        cls,
        goal: str,
        quoted_values: List[str],
        auth_scheme: str = "",
    ) -> Optional[str]:
        normalized_auth_scheme = str(auth_scheme or "").lower()
        if normalized_auth_scheme == "basic":
            username_match = re.search(
                r"\b(?:username|user\s+name|login)\s*(?:is|=|:)?\s*"
                r"(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z0-9@._:/+\-=]+))",
                goal,
                re.IGNORECASE,
            )
            password_match = re.search(
                r"\b(?:password|pass)\s*(?:is|=|:)?\s*"
                r"(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z0-9@._:/+\-=]+))",
                goal,
                re.IGNORECASE,
            )
            if username_match and password_match:
                username = cls._clean_goal_value(
                    username_match.group(1) or username_match.group(2) or username_match.group(3) or ""
                )
                password = cls._clean_goal_value(
                    password_match.group(1) or password_match.group(2) or password_match.group(3) or ""
                )
                token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
                return f"Basic {token}"

            basic_match = re.search(
                r"\bbasic\s+(?:auth|authorization|header)\s*(?:is|=|:)?\s*"
                r"(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z0-9._~+/=\-]+))",
                goal,
                re.IGNORECASE,
            )
            if basic_match:
                value = cls._clean_goal_value(
                    basic_match.group(1) or basic_match.group(2) or basic_match.group(3) or ""
                )
                if value.lower().startswith("basic "):
                    return value
                return f"Basic {value}"

        bearer_match = re.search(
            r"\bbearer(?:\s+token)?\s*(?:is|=|:)?\s*"
            r"(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z0-9._~+/=\-]+))",
            goal,
            re.IGNORECASE,
        )
        if bearer_match:
            token = cls._clean_goal_value(
                bearer_match.group(1) or bearer_match.group(2) or bearer_match.group(3) or ""
            )
            if token.lower().startswith("bearer "):
                return token
            return f"Bearer {token}"

        auth_match = re.search(
            r"\b(?:authorization|auth)(?:\s+(?:header|token))?\s*(?:is|=|:)?\s*"
            r"(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z0-9._~+/=\-]+))",
            goal,
            re.IGNORECASE,
        )
        if auth_match:
            return cls._clean_goal_value(
                auth_match.group(1) or auth_match.group(2) or auth_match.group(3) or ""
            )

        if quoted_values and "bearer" in goal.lower():
            token = quoted_values[0]
            if token.lower().startswith("bearer "):
                return token
            return f"Bearer {token}"
        return None

    @staticmethod
    def _safe_schema_default(field_name: str, field_schema: Dict[str, Any]) -> Tuple[bool, Any]:
        if "default" not in field_schema:
            return False, None
        value = field_schema.get("default")
        safe_value = redact_secrets({field_name: value}).get(field_name)
        if safe_value == "[REDACTED]":
            return False, None
        try:
            if "[REDACTED]" in json.dumps(safe_value, default=str):
                return False, None
        except TypeError:
            return False, None
        return True, safe_value

    @classmethod
    def _goal_mentions_field(cls, field_name: str, goal: str) -> bool:
        for alias in cls._field_aliases(field_name):
            alias_pattern = r"\b" + r"\s+".join(re.escape(part) for part in alias.split()) + r"\b"
            if re.search(alias_pattern, goal, re.IGNORECASE):
                return True
        return False

    @classmethod
    def _extract_array_goal_values(
        cls,
        field_name: str,
        field_schema: Dict[str, Any],
        goal: str,
        quoted_values: List[str],
        numeric_values: List[str],
        single_required_field: bool,
    ) -> Optional[List[Any]]:
        raw_item_schema = field_schema.get("items")
        item_schema: Dict[str, Any] = (
            raw_item_schema if isinstance(raw_item_schema, dict) else {}
        )
        item_schema = cls._schema_binding_candidates(item_schema)[0]
        item_type = str(item_schema.get("type") or "string")
        can_use_global_values = single_required_field or cls._goal_mentions_field(field_name, goal)
        if not can_use_global_values:
            return None

        enum_values = item_schema.get("enum")
        if isinstance(enum_values, list):
            matches: List[str] = []
            quoted_lookup = {value.lower() for value in quoted_values}
            goal_lower = goal.lower()
            for option in enum_values:
                option_text = str(option)
                option_lower = option_text.lower()
                if option_lower in quoted_lookup or re.search(
                    rf"(?<![A-Za-z0-9]){re.escape(option_lower)}(?![A-Za-z0-9])",
                    goal_lower,
                ):
                    matches.append(option_text)
            if matches:
                return matches

        if item_type in {"integer", "number"}:
            return numeric_values or None

        if quoted_values:
            return quoted_values

        named_value = cls._extract_named_goal_value(field_name, goal)
        if named_value:
            return [named_value]
        return None

    @classmethod
    def _merge_schema_dicts(cls, base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
        merged = dict(base)
        for key, value in overlay.items():
            if key in {"allOf", "oneOf", "anyOf"}:
                continue
            if key == "properties" and isinstance(value, dict):
                raw_properties = merged.get("properties")
                properties = dict(
                    raw_properties if isinstance(raw_properties, dict) else {}
                )
                for prop_name, prop_schema in value.items():
                    existing = properties.get(prop_name)
                    if isinstance(existing, dict) and isinstance(prop_schema, dict):
                        properties[prop_name] = cls._merge_schema_dicts(existing, prop_schema)
                    else:
                        properties[prop_name] = prop_schema
                merged["properties"] = properties
                continue
            if key == "required" and isinstance(value, list):
                required: List[str] = []
                existing_required = merged.get("required")
                if isinstance(existing_required, list):
                    required.extend(str(name) for name in existing_required if name is not None)
                for name in value:
                    normalized = str(name)
                    if name is not None and normalized not in required:
                        required.append(normalized)
                merged["required"] = required
                continue
            merged[key] = value
        return merged

    @classmethod
    def _resolve_all_of_schema(cls, schema: Dict[str, Any]) -> Dict[str, Any]:
        resolved = {key: value for key, value in schema.items() if key != "allOf"}
        all_of = schema.get("allOf")
        if isinstance(all_of, list):
            for option in all_of:
                if isinstance(option, dict):
                    resolved = cls._merge_schema_dicts(resolved, cls._resolve_all_of_schema(option))
        return resolved

    @classmethod
    def _schema_binding_candidates(cls, schema: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not isinstance(schema, dict):
            return [{}]

        variants: List[Dict[str, Any]] = []
        base = {key: value for key, value in schema.items() if key not in {"oneOf", "anyOf"}}
        for combinator in ("oneOf", "anyOf"):
            options = schema.get(combinator)
            if isinstance(options, list):
                for option in options:
                    if isinstance(option, dict):
                        variants.append(cls._resolve_all_of_schema(cls._merge_schema_dicts(base, option)))

        if variants:
            return variants
        return [cls._resolve_all_of_schema(schema)]

    @classmethod
    def _extract_goal_value_for_field(
        cls,
        field_name: str,
        field_schema: Dict[str, Any],
        goal: str,
        quoted_values: List[str],
        numeric_values: List[str],
        single_required_field: bool,
        field_location: str = "",
    ) -> Optional[str]:
        field_words = cls._normalized_field_words(field_name)
        field_lower = field_words.replace(" ", "_")
        schema_type = str(field_schema.get("type") or "string")
        id_like = bool(re.search(r"(^id$|_id$|id$|identifier|sku)", field_lower))
        search_like = field_lower in {"q", "query", "search", "term", "keyword", "keywords"} or any(
            token in field_lower for token in ("query", "search", "keyword")
        )

        if field_location == "header" and field_lower in {"authorization", "auth"}:
            auth_value = cls._extract_authorization_header_value(
                goal,
                quoted_values,
                auth_scheme=str(field_schema.get("x-hydra-auth-scheme") or ""),
            )
            if auth_value:
                return auth_value

        enum_value = cls._extract_enum_goal_value(field_schema, goal, quoted_values)
        if enum_value is not None:
            return enum_value

        named_value = cls._extract_named_goal_value(field_name, goal)
        if named_value:
            if (
                id_like
                and schema_type not in {"integer", "number"}
                and named_value.lower() not in {value.lower() for value in quoted_values}
                and not re.search(r"[\d_-]", named_value)
            ):
                return None
            return named_value

        if schema_type in {"integer", "number"}:
            if numeric_values and single_required_field:
                return numeric_values[0]
            default_found, default_value = cls._safe_schema_default(field_name, field_schema)
            if default_found:
                return default_value
            return None

        if id_like and quoted_values and single_required_field:
            return quoted_values[0]

        if id_like and numeric_values:
            return numeric_values[0]

        if quoted_values and (single_required_field or search_like):
            return quoted_values[0]

        if search_like:
            search_match = re.search(
                r"\b(?:search|find|lookup|query)\s+(?:for\s+)?(.+)$",
                goal,
                re.IGNORECASE,
            )
            if search_match:
                return cls._clean_goal_value(search_match.group(1))

        default_found, default_value = cls._safe_schema_default(field_name, field_schema)
        if default_found:
            return default_value

        return None

    @staticmethod
    def _api_field_locations(tool: Dict[str, Any]) -> Dict[str, str]:
        meta = tool.get("meta") if isinstance(tool, dict) else {}
        if not isinstance(meta, dict):
            return {}

        locations: Dict[str, str] = {}
        for meta_key, location in (
            ("path_params", "path"),
            ("query_params", "query"),
            ("header_params", "header"),
            ("cookie_params", "cookie"),
            ("body_params", "body"),
        ):
            names = meta.get(meta_key)
            if isinstance(names, list):
                for name in names:
                    if name is not None:
                        locations[str(name)] = location
        return locations

    @classmethod
    def _bind_api_first_fields(
        cls,
        properties: Dict[str, Any],
        required: List[str],
        goal: str,
        quoted_values: List[str],
        numeric_values: List[str],
        field_locations: Dict[str, str],
        default_location: str = "",
        credential_values: Optional[Dict[str, str]] = None,
    ) -> Optional[Dict[str, Any]]:
        single_required_field = len(required) == 1
        bound: Dict[str, Any] = {}

        for field_name in required:
            field_schema = properties.get(field_name, {})
            if not isinstance(field_schema, dict):
                field_schema = {}

            field_location = field_locations.get(field_name, default_location)
            field_bound = False
            for candidate_schema in cls._schema_binding_candidates(field_schema):
                nested_properties = candidate_schema.get("properties")
                nested_required = candidate_schema.get("required")
                if isinstance(nested_properties, dict):
                    nested_names = [str(name) for name in nested_required if name is not None] if isinstance(nested_required, list) else []
                    if not nested_names:
                        bound[field_name] = {}
                        field_bound = True
                        break
                    nested_bound = cls._bind_api_first_fields(
                        nested_properties,
                        nested_names,
                        goal,
                        quoted_values,
                        numeric_values,
                        {},
                        field_location or "body",
                        credential_values=credential_values,
                    )
                    if nested_bound is None:
                        default_found, default_value = cls._safe_schema_default(field_name, candidate_schema)
                        if default_found:
                            try:
                                bound[field_name] = cls._coerce_bound_value(default_value, candidate_schema)
                            except (TypeError, ValueError):
                                continue
                            field_bound = True
                            break
                        continue
                    bound[field_name] = nested_bound
                    field_bound = True
                    break

                if str(candidate_schema.get("type") or "") == "array":
                    array_values = cls._extract_array_goal_values(
                        field_name,
                        candidate_schema,
                        goal,
                        quoted_values,
                        numeric_values,
                        single_required_field,
                    )
                    if array_values is None:
                        default_found, default_value = cls._safe_schema_default(field_name, candidate_schema)
                        if default_found:
                            try:
                                bound[field_name] = cls._coerce_bound_value(default_value, candidate_schema)
                            except (TypeError, ValueError):
                                continue
                            field_bound = True
                            break
                        continue
                    try:
                        bound[field_name] = cls._coerce_bound_value(array_values, candidate_schema)
                    except (TypeError, ValueError):
                        continue
                    field_bound = True
                    break

                raw_value = cls._extract_goal_value_for_field(
                    field_name,
                    candidate_schema,
                    goal,
                    quoted_values,
                    numeric_values,
                    single_required_field,
                    field_location=field_location,
                )
                if raw_value is None or raw_value == "":
                    raw_value = cls._extract_credential_value_for_field(
                        field_name,
                        candidate_schema,
                        credential_values,
                        field_location=field_location,
                    )
                    if raw_value is None or raw_value == "":
                        continue
                try:
                    bound[field_name] = cls._coerce_bound_value(raw_value, candidate_schema)
                except (TypeError, ValueError):
                    continue
                field_bound = True
                break

            if not field_bound:
                return None

        return bound

    @classmethod
    def _bind_api_first_arguments(
        cls,
        tool: Dict[str, Any],
        goal: str,
        credential_values: Optional[Dict[str, str]] = None,
    ) -> Optional[Dict[str, Any]]:
        parameters = tool.get("parameters") if isinstance(tool, dict) else {}
        if not isinstance(parameters, dict):
            return {}
        parameters = cls._resolve_all_of_schema(parameters)
        raw_properties = parameters.get("properties")
        properties: Dict[str, Any] = (
            raw_properties if isinstance(raw_properties, dict) else {}
        )
        raw_required = parameters.get("required")
        required: List[Any] = raw_required if isinstance(raw_required, list) else []
        required = [str(name) for name in required if name is not None]
        if not required:
            return {}

        quoted_values = [
            cls._clean_goal_value(match.group(1) or match.group(2))
            for match in re.finditer(r'"([^"]+)"|\'([^\']+)\'', goal)
        ]
        numeric_values = re.findall(r"\b\d+(?:\.\d+)?\b", goal)
        return cls._bind_api_first_fields(
            properties,
            required,
            goal,
            quoted_values,
            numeric_values,
            cls._api_field_locations(tool),
            credential_values=credential_values,
        )

    async def _scout(self, target: str, domain: str, *, skip_api_probe: bool = False) -> tuple:
        """Stage 1: Single DB lookup for cache profile + protocol discovery.

        *skip_api_probe* (P1.4): still does the fast H8 cache lookup, but skips
        the SLOW (~18s) domain-root ``self.scout.scout(target)`` well-known-path
        sweep when the caller has determined it cannot help this target (a deep-
        URL in-page DOM action a domain-root API spec can never satisfy). The
        cache path is unaffected, so a warm domain still serves its profile.
        """
        cached_profile = self.archive.get_profile(domain)
        api_results = {"api_found": False}
        if not cached_profile and not skip_api_probe:
            api_results = await self.scout.scout(target)
        elif cached_profile:
            logger.info(f"SDK: Using cached profile for {domain}")
        else:
            # States what this function KNOWS, not a guess at which condition fired.
            # The caller (`_scout_worth_attempting`) skips for EITHER an in-page
            # DOM-action goal OR any deep URL, and `_scout` cannot tell them apart --
            # so the old "(deep-URL DOM-action target)" wording asserted a DOM-action
            # goal on every deep-URL READ goal too. Live on C23, whose goal
            # `_goal_requires_browser_action` classifies as False, the line read
            # "(deep-URL DOM-action target)" and made the goal look like something it
            # is not. Misattributed causes in logs cost real time three times in one
            # day; this one was self-inflicted.
            logger.info(
                "SDK: Skipping domain-root scout for %s (caller determined a "
                "domain-root well-known-path sweep cannot serve this target)", domain,
            )
        return api_results, cached_profile

    #: Tool actions that are ALWAYS available regardless of the page (H4 helpers).
    #: A cached profile made only of these means the page contributed nothing.
    _HELPER_ONLY_ACTIONS = frozenset({
        "evaluate_js", "extract_content", "navigate", "recompile_page",
        "scroll", "semantic_extract", "visual_mark", "web_read",
    })

    def _cached_tools_are_usable(self, cached_tools: Any) -> bool:
        """True when a cached profile carries at least one PAGE-DERIVED tool.

        Not a quality bar -- only a check that the page contributed something.
        See the call site for why serving a degenerate profile is worse than
        paying for one re-mount.
        """
        if not cached_tools:
            return False
        for tool in cached_tools:
            if not isinstance(tool, dict) or not str(tool.get("name") or "").strip():
                continue  # junk entry, not a tool
            action = str((tool.get("meta") or {}).get("action") or "")
            # An UNKNOWN action counts as page-derived. Only a positively
            # identified helper counts against a profile -- helpers always carry
            # a known action, while a legitimately cached page tool may be
            # stored without meta at all. Guessing the other way would discard
            # good profiles and re-mount needlessly.
            if action not in self._HELPER_ONLY_ACTIONS:
                return True
        return False

    async def _check_cache(
        self,
        domain: str,
        cached_profile: Any = _CACHE_PROFILE_UNSET,
        current_fingerprint: Optional[str] = None,
        current_axtree: Optional[Dict[str, Any]] = None,
        *,
        freshness_checker: Optional[Any] = None,
        url: Optional[str] = None,
        cached_validators: Optional[Any] = None,
    ) -> Optional[List]:
        """Return cached tools, validating drift only when fresh page data exists.

        Task 12 Wave 3: ``freshness_checker``/``url``/``cached_validators``
        add a CHEAP read-time liveness re-probe (see
        ``hydra_aci.memory.freshness.FreshnessChecker``) as a FINAL gate
        after every existing check (cache present, H8-memory match, drift)
        passes. This closes CRITICAL GAP (1) from the Task 12 findings: a
        warm mount must never silently serve stale tools just because its
        own stored fingerprint still matches -- a stale live source forces
        this method to return ``None`` (cache miss), which every caller
        (``orchestrator.mount`` via ``self.sdk._check_cache(...)``, and the
        legacy ``_export_dynamic_tools_legacy`` path) already treats as
        "re-run full discovery".

        Backward compatible: omitting all three (the default) is byte-for-
        byte the prior behavior. When omitted per-call, this method still
        falls back to ``self.freshness_checker`` (the SDK-instance-level
        seam set in ``__init__`` -- ``None`` unless a caller opts in), so
        ``orchestrator.mount``'s existing bare
        ``self.sdk._check_cache(domain, cached_profile)`` call gains the
        real re-probe the moment ``sdk.freshness_checker`` is configured,
        with no orchestrator-side changes required.
        """
        if cached_profile is _CACHE_PROFILE_UNSET:
            cached_profile = self.archive.get_profile(domain)
        if not cached_profile:
            return None
        # Rehydrate from the canonical persisted capabilities, overlaying the
        # private jit_tools execution metadata (incl. url) so HTTP bindings can
        # actually be rebuilt on a warm mount -- the redaction-safe
        # capabilities are url-stripped and would otherwise seed an empty
        # registry. Falls back to jit_tools for profiles saved without
        # capabilities.
        cached_tools = rehydrate_warm_seed_tools(
            cached_profile.get("capabilities"),
            cached_profile.get("jit_tools"),
        )
        if not cached_tools:
            return None
        if not self._cached_capabilities_match_h8_memory(domain, cached_profile):
            logger.info(f"SDK: H8 capability memory marked cached catalog for {domain} as stale.")
            return None
        if current_fingerprint is not None and self.archive.check_drift(
            domain,
            current_fingerprint,
            current_axtree,
        ):
            logger.info(f"SDK: Drift detected for {domain}. Invalidating cache.")
            return None

        active_checker = freshness_checker if freshness_checker is not None else self.freshness_checker
        if active_checker is not None:
            fresh = await self._warm_mount_is_fresh(
                domain,
                cached_profile,
                active_checker,
                url=url,
                cached_validators=cached_validators,
            )
            if not fresh:
                logger.info(
                    f"SDK: Warm-mount cache for {domain} failed read-time freshness "
                    "re-probe (stale); forcing re-discovery."
                )
                return None

        return cached_tools

    def _archive_tenant(self) -> str:
        """Task 12 Wave 3: resolve the tenant/namespace to use for archive
        calls made from new sdk.py wiring (warm-mount freshness gate, replay
        fast path), honoring ``HydraConfig.archive_default_tenant`` when
        present.

        Defensive against test doubles: many existing tests construct
        ``HydraSDK(config=unittest.mock.MagicMock())``. A bare
        ``MagicMock()`` auto-creates a truthy, non-string child mock for any
        attribute access, so a plain ``getattr(..., default)`` would return
        that mock instead of the intended default. The explicit
        ``isinstance(..., str)`` check filters that out and falls back to
        ``"default"`` -- ``KnowledgeArchive``'s own default tenant -- so
        existing single-tenant callers see no behavior change.
        """
        tenant = getattr(self.config, "archive_default_tenant", None)
        return tenant if isinstance(tenant, str) and tenant else "default"

    @staticmethod
    def _parse_archive_timestamp(value: Any) -> Optional[float]:
        """Best-effort conversion of a ``site_profiles.updated_at`` SQLite
        ``TIMESTAMP`` string (``YYYY-MM-DD HH:MM:SS``, UTC, no tz suffix)
        into a Unix timestamp for
        ``hydra_aci.memory.freshness.FreshnessPolicy.observed_at``.

        Returns ``None`` (never observed -> ``FreshnessPolicy.is_expired()``
        is always True -> a live re-probe is always attempted) on any parse
        failure -- the safe direction, since it can only ever trigger *more*
        revalidation, never cause a stale cache to be trusted.
        """
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value:
            try:
                return (
                    datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=timezone.utc)
                    .timestamp()
                )
            except ValueError:
                return None
        return None

    async def _warm_mount_is_fresh(
        self,
        domain: str,
        cached_profile: Dict[str, Any],
        freshness_checker: Any,
        *,
        url: Optional[str] = None,
        cached_validators: Optional[Any] = None,
    ) -> bool:
        """Task 12 Wave 3: cheap read-time liveness re-probe for a warm-mount
        cache hit.

        NEVER trusts the cached generation's own stored fingerprint as
        evidence of liveness -- always asks
        ``hydra_aci.memory.freshness.FreshnessChecker.check_liveness`` to
        (cost-permitting) contact the live source. Fails closed (treats the
        cache as stale) whenever the checker cannot affirmatively confirm
        freshness, so the caller (``_check_cache``) returns ``None`` and
        lets full discovery run again rather than silently serving a
        possibly-stale catalog.
        """
        ttl_override: Optional[int] = None
        overrides = getattr(self.config, "archive_freshness_ttl_overrides", None)
        if isinstance(overrides, dict):
            raw_override = overrides.get(SourceType.DOM.value)
            if isinstance(raw_override, (int, float)):
                ttl_override = int(raw_override)

        policy = FreshnessPolicy(
            source_type=SourceType.DOM.value,
            observed_at=self._parse_archive_timestamp(cached_profile.get("updated_at")),
            max_age_seconds=ttl_override,
        )
        validators = cached_validators if cached_validators is not None else CachedValidators()
        probe_url = url or f"https://{domain}/"
        verdict = await freshness_checker.check_liveness(probe_url, validators, policy=policy)
        return bool(getattr(verdict, "fresh", False))

    def _select_browser_backend(
        self,
        goal: Optional[str],
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
    ) -> str:
        """The engine this session's browser must use IF it is ever started.

        ONE owner, so a browser acquired LAZILY -- a browserless structured
        session promoted by `navigate` -- gets exactly the engine an eager
        ``_launch`` would have picked. The engine is fixed at enclave
        CONSTRUCTION, so choosing it only in ``_launch`` meant a promoted browser
        silently degraded to plain chromium: losing the stealth posture at
        precisely the moment we promote BECAUSE the browserless path was refused.
        """
        return select_engine(
            {
                "goal_complexity": "complex_interaction" if goal else "probe_compatible",
                "config": self.config,
                "cdp_url": cdp_url,
                "browserbase_api_key": browserbase_api_key,
            }
        )

    async def _launch(
        self,
        session_id,
        target,
        goal,
        mode,
        credentials,
        cdp_url,
        browserbase_api_key,
        browserbase_project_id,
        parsed,
        context: Optional[HydraExecutionContext] = None,
    ):
        """Stage 2: Create session, launch browser, attach per-session heads."""
        goal_complexity = "complex_interaction" if goal else "probe_compatible"
        # NOTE: `hostile` means "H7 has ALREADY OBSERVED anti-automation signals"
        # (see select_engine's contract) -- it must NOT be derived from `mode`.
        # `mode` defaults to "stealth" on every public entrypoint, so deriving it
        # that way marked EVERY mount hostile, which took the maximum-evasion
        # engine (camoufox, a Firefox fork) even on a plain static site. Playwright's
        # CDP endpoint is Chromium-only, so Head 2's Accessibility.getFullAXTree
        # then failed on every browser mount and compiled an EMPTY stub tree --
        # the driver was handed a degraded tool menu for every interactive class.
        # Stealth-by-default is preserved: config.stealth_preferred (True by
        # default) still selects a stealth engine, now the CDP-capable patchright.
        # Max evasion is still reachable via observed hostility, an explicit
        # config.stealth_mode, or HYDRA_BROWSER_BACKEND=camoufox.
        selected_backend = self._select_browser_backend(
            goal, cdp_url, browserbase_api_key
        )
        session = await self.kernel.create_session(
            session_id, target, goal, mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            browser_backend=selected_backend,
        )
        session["config"] = self.config
        session["goal_complexity"] = goal_complexity
        session["selected_browser_backend"] = selected_backend
        if context is not None:
            session["execution_context"] = context

        # Populate credentials into Head 6 Vault
        credential_names = self._load_credentials_into_vault(session_id, credentials, context=context)
        session["credential_names"] = credential_names

        # Start browser
        page = await session["enclave"].start(browserbase_project_id=browserbase_project_id)
        self._refresh_session_fingerprint_report(session)
        if context is not None:
            context.mark_browser_launched(True)

        # C8: Per-session isolated heads
        sniffer = self._sniffer_factory(max_calls=self.config.sniffer_max_calls)
        sniffer.attach(page)
        session["sniffer"] = sniffer
        session["camouflage"] = self._camouflage_factory()
        if context is not None:
            context.mark_head("H3", "attached")
            self._mark_h5_active(session, context)

        # Navigate
        full_url = target if parsed.scheme else f"https://{target}"
        logger.info(f"SDK: Navigating browser to {full_url}")

        # P4 compliance: honour robots.txt / authorized-use check if the
        # enclave exposes the helper.  Be defensive — skip if absent.
        check_fn = getattr(session["enclave"], "check_navigation_allowed", None)
        if check_fn is not None:
            try:
                allowed = await check_fn(full_url)
                if not allowed and self.config.respect_robots:
                    raise PermissionError(
                        f"Navigation to {full_url!r} is disallowed by robots policy."
                    )
            except PermissionError:
                raise
            except EgressDenied as exc:
                hint = egress_denial_hint(exc.decision)
                raise PermissionError(
                    f"Navigation to {full_url!r} was blocked by Hydra's egress/SSRF "
                    f"policy ({exc.decision.detail or exc.decision.reason.value}). {hint}".strip()
                ) from exc
            except Exception as exc:
                logger.warning(
                    "check_navigation_allowed raised unexpectedly for %s: %s — skipping check",
                    full_url, exc,
                )

        # §2A.1a / invariant 15: drive the kernel FSM to DISCOVERING BEFORE the
        # H5 navigate action runs, exactly as the structured mount does
        # (orchestrator._attempt_structured_mount applies DISCOVER before it
        # surfaces any capability). Navigating -- and its H7 checkpoint --
        # while the runtime is still CREATED violated invariant 15 and made the
        # challenge guard mis-fire from a pre-READY state. A session that is not
        # runtime-managed (a legacy plain-dict test double) is left untouched.
        runtime = session.get("runtime")
        if (
            isinstance(runtime, HydraSessionRuntime)
            and runtime.snapshot().state is LifecycleState.CREATED
        ):
            await self.kernel.apply_event(session_id, LifecycleEvent.DISCOVER)

        await self._execute_browser_navigation(page, session_id, full_url)

        return session, page

    async def _compile(
        self,
        session_id: str,
        domain: str,
        api_results: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Stage 3: Compile AXTree and generate JIT tool schemas."""
        await self.refresh_schemas(session_id, api_results)
        # An initial mount compiles WITHOUT the agent-loop settle, so a compile
        # taken while an `aria-modal` onboarding/NUX dialog is up (it captures the
        # WHOLE accessibility tree) -- or before a slow page's async content
        # rendered -- yields a tiny tree with the real form invisible, and the
        # agent has no type/click actuator (it then falls back to raw
        # evaluate_js). Only at mount finalization (never inside refresh_schemas,
        # which keeps its byte-identical settle=False contract) deblock such an
        # underpopulated compile once: settle, dismiss the overlay, recompile.
        await self._deblock_underpopulated_compile(session_id)

        session = self.kernel.sessions[session_id]
        # The raw candidate pool most recently compiled (by refresh_schemas,
        # just above) -- read from the private seed field, never from
        # ``session["jit_tools"]`` (which is only ever a regenerated
        # projection of the registry, written by ``_sync_session_capabilities``).
        # Merge sniffer-discovered API tools into the registry seed (dedup by
        # name), then sync. Extracted to _merge_sniffer_tools so recompile_page
        # (WS4a) re-merges XHR endpoints the sniffer captured since mount.
        self._merge_sniffer_tools(session_id)
        self._sync_session_capabilities(session_id)

        jit_tools = list(session.get("_registry_seed_tools") or [])
        if jit_tools:
            self.archive.vector_store.index_tools(domain, jit_tools)

        credential_names = session.get("credential_names") or []
        credentials = (
            self._credential_values_from_vault(session_id, credential_names)
            if credential_names
            else {}
        )
        await self._maybe_replay_auth_pattern(session, domain, credentials)

    async def _capture(self, session_id: str, page):
        """Stage 5: Capture screenshot for visual trace."""
        try:
            path = self.config.screenshots_dir / f"{session_id}_final.png"
            await page.screenshot(path=str(path))
            logger.info(f"SDK: Screenshot saved to {path}")
        except Exception as e:
            logger.warning(f"SDK: Screenshot failed: {e}")

    async def refresh_schemas(
        self,
        session_id: str,
        api_results: Optional[Dict[str, Any]] = None,
        *,
        settle: bool = False,
    ) -> None:
        """Re-compiles AXTree and rebuilds JIT tool list for a session.

        ``settle`` (opt-in; used by the agent loop after a
        navigate/click/submit browser action) waits a bounded, best-effort
        amount for async/progressive content to render *before* the AXTree is
        recompiled, so the next step reads a settled page rather than a stale
        loading shell (e.g. flight-fare / ticket-price search results that
        stream in via XHR after the search click, or a ``setTimeout``-injected
        body). This mirrors the data-plane ``scrape()`` path, which already
        waits via :func:`wait_for_rendered_content` before compiling — §2A.1a
        Layer 2's precedence is a *single shared substrate* that "governs the
        data plane (``extract``/``scrape``) and the action plane
        (``run``/``mount``/``execute``) identically", so the action-plane
        recompile must settle exactly as the data-plane read does. Existing
        callers (default ``settle=False``) are byte-identical.
        """
        session = self.kernel.sessions[session_id]
        page = session["enclave"].page

        if settle:
            # The goal-value settle is charged against a PER-SESSION budget, not
            # just a per-wait bound: a run whose page never shows the value would
            # otherwise pay the per-wait cap on every one of its nav steps and
            # spend most of its wall clock waiting for something not coming.
            spent = float(session.get("_value_settle_spent_s") or 0.0)
            budget = float(getattr(self.config, "value_settle_budget_s", 45.0))
            spent += await self._settle_dynamic_content(
                page,
                goal=str(session.get("goal") or ""),
                value_budget_s=max(0.0, budget - spent),
            )
            session["_value_settle_spent_s"] = spent

        tree_results = await self.compiler.compile_tree(page)
        session["axtree"] = tree_results["simplified"]
        session["axtree_markdown"] = self.compiler.to_markdown(tree_results["simplified"])
        session["axtree_fit_markdown"] = self.compiler.to_markdown(tree_results["simplified"], fit=True)
        session["fingerprint_hash"] = tree_results["fingerprint"]
        session["head_capabilities"] = self._collect_native_head_capabilities(
            session_id,
            tree_results,
            api_results,
        )

        api_tools = api_results.get("fallback_tools", []) if api_results else []
        # Thread the session goal so Head 4 relevance-ranks tools within the
        # token budget (goal-relevant tools survive truncation, not DOM order).
        goal = session.get("goal")
        jit_tools = self.schema_engine.compile_schema(
            tree_results["simplified"],
            api_tools=api_tools,
            goal=goal,
            include_control_primitives=bool(session.get("include_control_primitives", False)),
        )
        # WebMCP: the tools the page DECLARES (document.modelContext), consumed
        # as a Head-1 probe of the rendered page and placed ahead of the tools
        # Head 2 inferred from its DOM. One evaluate; a page without it adds nothing.
        from . import webmcp as _webmcp
        declared_tools = _webmcp.to_tools(await _webmcp.probe(page))
        if declared_tools:
            jit_tools = declared_tools + list(jit_tools or [])
            session["webmcp_tools"] = declared_tools
            logger.info("SDK: %d WebMCP-declared tool(s) placed ahead of the DOM tools.", len(declared_tools))
        session["_registry_seed_tools"] = jit_tools
        self._sync_session_capabilities(session_id)
        logger.info(f"SDK: Refreshed schemas. Generated {len(jit_tools)} tools.")

    async def _settle_dynamic_content(
        self,
        page: Any,
        *,
        goal: str = "",
        value_budget_s: Optional[float] = None,
    ) -> float:
        """Bounded, best-effort settle for async/progressive page content
        before the action plane recompiles the AXTree. NEVER raises.

        Returns the seconds spent on signal 3 (the goal-value wait) so the
        caller can charge it against a per-session budget; the other signals are
        individually capped and are not accounted.

        Three complementary, individually-capped signals — matching the ways
        a modern page finishes rendering *after* ``networkidle`` on the initial
        navigation is already satisfied:

        1. A bounded ``wait_for_load_state("networkidle")`` catches content that
           keeps streaming in over XHR after an in-page action (e.g. a flight
           metasearch that polls fares for several seconds after the "Search"
           click, or a price/availability panel that hydrates on demand). A
           click/submit does not itself re-arm the navigation-time networkidle
           wait, so without this the recompile races the still-loading results
           and reads a stale shell.
        2. :func:`wait_for_rendered_content` (shared with the data-plane
           ``scrape()`` path) catches a ``setTimeout``-injected body that grows
           past a bare boilerplate shell with no further network activity.
        3. :func:`wait_for_goal_value` catches the case neither of the above can
           see: a page that satisfies BOTH of them with a hydrated
           chrome-and-nav shell and streams the value in afterwards. MEASURED on
           ticketmaster event pages, three samples: networkidle at 3.7s / 7.3s /
           never and the body past the render threshold within ~1s, while the
           first PRICE reached the visible text at 26.1s / 16.2s. Signals 1 and 2
           therefore declared the page settled 9-19s before the answer existed,
           and the AXTree was compiled over a page that genuinely had no price —
           which is why "8 real browser steps, has_price=False" was read as an
           extraction defect when nothing downstream had anything to extract.

        Signal 3 runs LAST, after the consent/NUX dismissals below, because
        dismissing an overlay can itself trigger the load that produces the
        value; and it is the only signal with a per-session budget, because it
        is the only one that can legitimately want to wait on every step.

        It spends time the AXTree compile could have had: the agent loop wraps
        this whole recompile in ``post_nav_recompile_timeout_seconds`` (60s), so
        a full signal-3 wait leaves ``compile_tree`` less room and a slow compile
        can be cut, costing that step its refreshed tool menu (already a handled,
        logged, best-effort loss). That trade is deliberate and it only ever
        happens in the case where it is cheap: signal 3 spends nothing at all
        when the value is already on the page (one ``page.evaluate`` -- measured
        live at 0.0-0.4s on three real price pages), so the only compile it can
        starve is a compile of a page that does NOT contain what the run was
        sent for.

        A page that never reaches ``networkidle`` (streaming / keepalive) or
        whose body simply takes longer than the caps just times out and
        proceeds — extraction is best-effort by contract, and an already-idle
        page resolves immediately, so the common case adds ~no latency. Silently
        no-ops on a page object that does not expose the Playwright wait APIs
        (e.g. a test double).
        """
        timeout_s = float(getattr(self.config, "recompile_settle_timeout_s", 8.0))
        load_state = getattr(page, "wait_for_load_state", None)
        if callable(load_state):
            try:
                await asyncio.wait_for(load_state("networkidle"), timeout=timeout_s)
            except Exception as exc:  # noqa: BLE001 - streaming/keepalive/stub page: proceed
                logger.debug("SDK: recompile settle networkidle wait skipped: %s", exc)

        from .data.fetch_ladder import wait_for_goal_value, wait_for_rendered_content

        await wait_for_rendered_content(page)
        # A cookie/consent overlay left up after load intercepts every click
        # (Playwright's actionability wait then times out), so dismiss it once the
        # page has settled -- BEFORE the agent tries to interact.
        await self._dismiss_consent_overlay(page)
        # An `aria-modal` onboarding/NUX dialog (e.g. MediaWiki's "Welcome to
        # Wikipedia" edit popup) captures the WHOLE accessibility tree, so the
        # compile sees only the dialog and the real form (textarea, buttons) is
        # invisible to the agent -- forcing a raw evaluate_js escape hatch.
        # Dismiss it here so the compile surfaces proper type/click actuators.
        await self._dismiss_nux_overlay(page)

        # Signal 3, last and budgeted. A caller that passes no budget gets the
        # per-wait bound alone; `refresh_schemas` passes what is left of the
        # session's.
        per_wait_s = float(getattr(self.config, "value_settle_timeout_s", 20.0))
        if value_budget_s is not None:
            per_wait_s = min(per_wait_s, max(0.0, float(value_budget_s)))
        if per_wait_s <= 0 or not goal:
            return 0.0
        started = time.monotonic()
        found = await wait_for_goal_value(page, goal, timeout_ms=int(per_wait_s * 1000))
        elapsed = time.monotonic() - started
        if elapsed >= 1.0:
            logger.info(
                "SDK: goal-value settle waited %.1fs (value_present=%s) before recompiling",
                elapsed, found,
            )
        return elapsed

    # Known consent-management-platform accept buttons (specific -> low false
    # positive), then a conservative "accept-labelled button inside a
    # cookie/consent/gdpr container" fallback. JS click (no actionability wait),
    # same-frame only (an iframe CMP is left to H7). Returns a short label of
    # whatever it clicked, or null.
    _CONSENT_DISMISS_JS = r"""
    () => {
      const vis = (el) => el && el.offsetParent !== null && el.getBoundingClientRect().height > 0;
      const clickIf = (el) => { if (vis(el)) { try { el.click(); return true; } catch (e) {} } return false; };
      const known = [
        '#onetrust-accept-btn-handler', '.onetrust-close-btn-handler',
        '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll',
        '#CybotCookiebotDialogBodyButtonAccept',
        '#didomi-notice-agree-button', '.didomi-continue-without-agreeing',
        'button[aria-label="Accept all"]', 'button[title="Accept all"]',
        '.cc-allow', '.cc-dismiss', '.js-accept-cookies',
        '[data-testid="cookie-policy-manage-dialog-accept-button"]',
        '[data-role="acceptAll"]',
      ];
      for (const sel of known) { if (clickIf(document.querySelector(sel))) return sel; }
      const containers = document.querySelectorAll(
        '[id*="consent" i],[class*="consent" i],[id*="cookie" i],[class*="cookie" i],' +
        '[id*="gdpr" i],[class*="gdpr" i],[aria-label*="cookie" i],[aria-label*="consent" i]');
      const acceptRe = /^(accept all|accept|i agree|agree|allow all|got it|i understand|yes, i.?m happy)\b/i;
      for (const c of containers) {
        if (!vis(c)) continue;
        for (const b of c.querySelectorAll('button,[role="button"],a')) {
          const t = (b.innerText || b.textContent || '').replace(/\s+/g, ' ').trim();
          if (t.length <= 30 && acceptRe.test(t) && clickIf(b)) return t.slice(0, 40);
        }
      }
      return null;
    }
    """

    async def _dismiss_consent_overlay(self, page: Any) -> None:
        """Best-effort dismiss of a cookie/consent overlay so it stops
        intercepting clicks. Bounded; never raises."""
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate):
            return
        try:
            import asyncio as _asyncio
            clicked = await _asyncio.wait_for(evaluate(self._CONSENT_DISMISS_JS), timeout=3.0)
            if clicked:
                logger.info("SDK: dismissed a consent/cookie overlay (%r)", clicked)
                try:
                    await page.wait_for_timeout(400)
                except Exception:
                    pass
                # Deliberately NO early return. _CONSENT_DISMISS_JS matches broadly
                # ('[class*="cookie" i]', '[id*="consent" i]', ...), so a truthy
                # result can be a benign cookie-policy element rather than the real
                # dialog. Returning here left a cross-origin CMP covering the page:
                # live board C17d mounted with the Guardian's sourcepoint CMP iframe
                # still visible, which made the newsletter email input (a real field
                # labelled "Enter your email") report visible:false, so head2's input
                # scan emitted nothing and Head 4 compiled 47 click tools and ZERO
                # `type` tools -- the driver clicked 5x and never typed (F-02).
                # The iframe sweep below is cheap when no CMP iframe exists.
        except Exception:  # noqa: BLE001 - overlay dismissal is best-effort
            pass
        # Many major sites (e.g. the Guardian's Sourcepoint CMP) render consent in
        # a cross-origin IFRAME the same-frame JS above can't reach. Reach into a
        # CMP-like iframe with frame_locator (works cross-origin) and click a
        # recognised accept control. Bounded; never raises.
        frame_locator = getattr(page, "frame_locator", None)
        if not callable(frame_locator):
            return
        _accept_labels = (
            "Yes, I'm happy", "Yes, I’m happy", "Accept all", "Accept All",
            "I accept", "Accept", "Agree", "I agree", "Continue",
        )
        for iframe_sel in (
            'iframe[title*="consent" i]', 'iframe[id*="sp_message" i]',
            'iframe[src*="privacy" i]', 'iframe[title*="privacy" i]',
            'iframe[src*="consent" i]',
        ):
            try:
                frame = page.frame_locator(iframe_sel).first
                for label in _accept_labels:
                    btn = frame.get_by_role("button", name=label, exact=False)
                    try:
                        if await btn.count() == 0:
                            continue
                        await btn.first.click(timeout=2500)
                        logger.info("SDK: dismissed an iframe consent CMP (%r)", label)
                        await page.wait_for_timeout(500)
                        return
                    except Exception:
                        continue
            except Exception:  # noqa: BLE001 - best-effort per iframe
                continue

    # Onboarding/NUX/welcome-tour dismiss vocabulary. Every label is
    # NON-consequential -- it closes an intro overlay; none submit, pay, delete,
    # publish, or save. Consent ("accept"/"agree") is a separate handler, and a
    # challenge/captcha never carries these labels, so this cannot silently
    # solve a wall or trigger a mutation. Scoped to a visible modal/dialog/
    # onboarding container so an unrelated in-page "Skip"/"Got it" link is left
    # alone. JS click (no actionability wait), same-frame only.
    _NUX_DISMISS_JS = r"""
    () => {
      const vis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return el.offsetParent !== null && r.height > 0 && r.width > 0 && s.visibility !== 'hidden';
      };
      const dismissRe = /^(start editing|get started|skip( tour| all| for now)?|got it|no thanks|not now|maybe later|dismiss|continue editing|no,? thanks)$/i;
      const containerSel = '[role="dialog"], [aria-modal="true"], .oo-ui-window-active, .oo-ui-dialog, [class*="onboard" i], [class*="welcome" i], [class*="nux" i], [class*="tour" i]';
      for (const c of document.querySelectorAll(containerSel)) {
        if (!vis(c)) continue;
        for (const b of c.querySelectorAll('button, [role="button"], a')) {
          const t = (b.innerText || b.textContent || '').replace(/\s+/g, ' ').trim();
          if (t.length <= 24 && dismissRe.test(t)) {
            try { b.click(); return t.slice(0, 40); } catch (e) {}
          }
        }
      }
      return null;
    }
    """

    @staticmethod
    def _axtree_node_count(node: Any) -> int:
        """Total nodes in a simplified AXTree subtree (bounded, never raises)."""
        if not isinstance(node, dict):
            return 0
        total = 1
        for child in node.get("children") or []:
            total += HydraSDK._axtree_node_count(child)
        return total

    async def _deblock_underpopulated_compile(self, session_id: str) -> None:
        """If the just-compiled AXTree is underpopulated (a modal captured it, or
        a slow page had not rendered), settle + dismiss the blocking overlay and
        recompile ONCE, keeping the result only if it surfaced more nodes. A
        normal page (many nodes) returns immediately, so the common mount path is
        unchanged. Bounded; never raises (best-effort mount robustness)."""
        session = self.kernel.sessions.get(session_id)
        if not session:
            return
        current = session.get("axtree")
        if not self._axtree_looks_underpopulated(current):
            return
        page = None
        enclave = session.get("enclave")
        if enclave is not None:
            page = getattr(enclave, "page", None)
        if page is None:
            return
        before = self._axtree_node_count(current)
        try:
            from .data.fetch_ladder import wait_for_rendered_content

            try:
                await wait_for_rendered_content(page)
            except Exception:  # noqa: BLE001 - best-effort settle
                pass
            await self._dismiss_consent_overlay(page)
            await self._dismiss_nux_overlay(page)
            # Recompile + rebuild the JIT catalog via refresh_schemas so the full
            # compile + storage happens exactly once, in one place. Dismissing a
            # tree-capturing modal / settling async content only ever reveals
            # more of the page, so a plain recompile is safe here.
            await self.refresh_schemas(session_id)
        except Exception as exc:  # noqa: BLE001 - deblock is best-effort
            logger.debug("SDK: underpopulated-compile deblock skipped: %s", exc)
            return
        after = self._axtree_node_count(session.get("axtree"))
        if after > before:
            logger.info(
                "SDK: deblocked an underpopulated mount compile (%d -> %d nodes)",
                before,
                after,
            )

    @staticmethod
    def _axtree_looks_underpopulated(node: Any) -> bool:
        """A compile is 'underpopulated' when the whole accessibility tree is
        suspiciously small (<= 15 nodes). That is almost never a real,
        ready-to-use page: it is either an `aria-modal` dialog that has shrunk
        the tree to just itself, or a slow page whose async content had not
        rendered when the compile ran. Either way a settle-dismiss-recompile is
        worth one attempt. A normal page (many nodes) returns False, so the
        common path is unchanged."""
        if not isinstance(node, dict):
            return False
        return HydraSDK._axtree_node_count(node) <= 15

    async def _dismiss_nux_overlay(self, page: Any) -> None:
        """Best-effort dismiss of an onboarding/NUX/welcome MODAL that captures
        the accessibility tree so the compile can surface the real form's
        actuators. Only clicks non-consequential dismiss controls. Bounded;
        never raises. See :data:`_NUX_DISMISS_JS` for the safety rationale."""
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate):
            return
        try:
            import asyncio as _asyncio
            clicked = await _asyncio.wait_for(evaluate(self._NUX_DISMISS_JS), timeout=3.0)
        except Exception:  # noqa: BLE001 - overlay dismissal is best-effort
            return
        if not clicked:
            return
        logger.info("SDK: dismissed an onboarding/NUX modal (%r)", clicked)
        # The revealed form needs a moment to render before the compile reads it.
        try:
            await page.wait_for_timeout(600)
        except Exception:  # noqa: BLE001 - stub page
            pass
        from .data.fetch_ladder import wait_for_rendered_content
        try:
            await wait_for_rendered_content(page)
        except Exception:  # noqa: BLE001 - best-effort settle
            pass

    # ── Task 13: structured-first fetch ladder ────────────────────────────────

    def _get_fetch_ladder(self) -> Any:
        """Lazily construct and cache the one ``FetchLadder`` this SDK
        instance reuses across ``scrape``/``extract`` calls (see
        ``hydra_aci.data.fetch_ladder`` docstring for the rung order and the
        rationale for sharing one instance)."""
        if self._fetch_ladder is None:
            from .data.fetch_ladder import FetchLadder

            self._fetch_ladder = FetchLadder()
        return self._fetch_ladder

    @staticmethod
    def _direct_fetch_status_ok(provenance: Any) -> bool:
        """§2A.1a tier A3 accepts a body only on a 2xx status ("GET it; 2xx +
        structured content-type -> parse").

        The H8 cache rung carries no HTTP status (it is a re-probe-verified
        fresh snapshot, not a live response) -- a missing/None status is
        therefore acceptable. A *present* status must be 2xx, so a
        rate-limit/error body (e.g. a GitHub ``403 {"message": "API rate
        limit exceeded"}`` JSON, or a WMF ``403`` block page) never
        masquerades as a goal-sufficient structured result: the rung declines
        and the caller degrades to the next eligible route.
        """
        from .data.provenance import status_is_servable

        return status_is_servable(provenance)

    async def _direct_structured_fetch(
        self, target: str, goal: Optional[str] = None, *, allow_tier_d_html: bool = True
    ) -> Optional[Any]:
        """§2A.1a Layer 2 tiers A3-D: one browserless acquisition of the
        LITERAL *target*.

        *allow_tier_d_html* gates ONLY the tier-D real-HTML rung. The
        browser-observation surfaces (``probe()`` / ``export_dynamic_tools``)
        pass ``False`` so a content-bearing HTML page whose goal-relevant data
        actually arrives by XHR is not served as a (goal-insufficient) static
        read that pre-empts the very browser session those callers exist to
        observe. The A3 structured (JSON/XML/RSS) rung is unaffected -- a real
        machine endpoint is always a legitimate browserless route.

        The mount()/run() structured-first seam that closes the divergence
        plan.md §2A.1a records at line 364 / line 374 (invariant 13): the H1
        scout only probes fixed well-known paths at the *domain root* and the
        H8 cache is keyed by domain, so an explicit API/JSON/XML/RSS target
        that is itself directly fetchable used to launch a full browser. This
        reuses the existing data-plane fetch ladder (``fetch_structured`` =
        cache+api, ``fetch_document`` = cache+static) -- one shared substrate,
        already egress/robots/rate-limit gated and importing no
        Playwright/vision/OCR. A browser is reached only after this browserless
        structured rung declines.

        Returns the structured payload discoverable by a single browserless
        GET, or ``None`` (never raises) when the target is not itself a
        directly-fetchable *structured* resource:

        - **A3** -- a 2xx JSON body of the literal target (api rung) -> its
          parsed ``data``; a 2xx bare XML/RSS/Atom/plain-text body (static
          rung's ``_structured_text_result`` path, ``content_html is None``)
          -> its raw text.
        - **cache** -- a re-probe-verified fresh H8 snapshot -> its data/markdown.

        - **D (tier D static HTML)** -- a real, server-rendered HTML page
          rendered to markdown, served browserless ONLY for a *read* *goal*.
          ``_from_static`` has already rejected JS/SPA shells (an SPA whose
          data arrives by XHR behind a plain HTML shell returns ``None`` from
          the static rung via ``_looks_like_spa``), so a static document that
          reaches here is genuine server-rendered content -- and reading it
          (Wikipedia/MDN/docs, C7/C8) must not launch a browser, which is the
          §2A.1a last resort. This reconciles the plan.md line-373 'A3 =
          structured only' wording with §2A.1a's tier-D static-HTML rung by
          discriminating on goal-sufficiency (read vs action), not HTML-ness.

        A goal that must *interact* with the page (fill/submit a form,
        transact, authenticate, mutate content -- ``_goal_requires_browser_
        action``) is NOT served from static HTML: it escalates to the browser
        exactly as ``test_mount_real_html_action_goal_falls_back_to_browser``
        requires, because static data cannot satisfy an action.

        Returns ``None`` (so the caller escalates to a browser, tier E/F) when
        the target is a JS/SPA shell, a real-HTML document under an *action*
        goal, is bot-blocked or errored (non-2xx), or is otherwise not
        browserlessly acquirable. Never reaches the ladder's browser rung
        itself (the narrower ``fetch_structured``/``fetch_document``
        entrypoints stop at the static rung).
        """
        ladder = self._get_fetch_ladder()
        try:
            structured = await ladder.fetch_structured(target, sdk=self)
        except Exception as exc:  # noqa: BLE001 - any ladder failure just falls through
            logger.debug("mount: A3 direct structured fetch failed for %s: %s", target, exc)
            structured = None
        if (
            structured is not None
            and structured.provenance is not None
            and structured.provenance.method in ("cache", "api")
            and self._direct_fetch_status_ok(structured.provenance)
            and structured.data is not None
        ):
            return structured.data
        try:
            document = await ladder.fetch_document(target, sdk=self)
        except Exception as exc:  # noqa: BLE001 - any ladder failure just falls through
            logger.debug("mount: A3 direct document fetch failed for %s: %s", target, exc)
            return None
        if (
            document is not None
            and document.provenance is not None
            and document.markdown is not None
            and self._direct_fetch_status_ok(document.provenance)
        ):
            method = document.provenance.method
            # §2A.1a tier A3 accepts genuine *structured* text served
            # browserlessly (JSON/XML/RSS/plain text -- the static rung's
            # ``_structured_text_result`` path, discriminated by
            # ``content_html is None``).
            a3_structured_text = method == "static" and document.content_html is None
            # §2A.1a tier D: a real, server-rendered HTML page (content_html
            # present) rendered to markdown, served browserless ONLY for a
            # *read* goal. ``_from_static`` already rejected JS/SPA shells
            # (``_looks_like_spa``), so this is genuine content; the browser is
            # the last resort (tiers E/F), so reading it must not launch one. An
            # *action* goal still escalates to the browser -- static data cannot
            # satisfy an interaction (fill/submit/transact/authenticate).
            tier_d_read = (
                allow_tier_d_html
                and method == "static"
                and document.content_html is not None
                and not _goal_requires_browser_action(goal)
                and _tier_d_prose_len(document.markdown) >= _TIER_D_MIN_PROSE
            )
            # A verified-fresh H8 cache snapshot (method ``cache``) is a
            # previously-verified result and may replay browserlessly.
            warm_cache = method == "cache"
            # NOTE: wiring the reader_proxy render bypass into this rung is
            # DEFERRED -- doing so naively made scrape()/mount() prefer the proxy
            # over the browser drift-detection/cache-route path and regressed 5
            # hermetic tests. It needs per-path design (read-only mount only, not
            # the warm-cache/drift path) + test reconciliation; tracked, not shipped.
            if a3_structured_text or tier_d_read or warm_cache:
                return document.markdown
        return None

    async def _extract_via_fetch_ladder(
        self, target: str, schema: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Task 13 ``extract()`` structured-first fast path: cache/api rungs
        only (never static, never browser). Maps the discovered JSON onto
        *schema* (``map_json_to_schema``) with NO LLM call, then validates
        conformance -- coercing once (``coerce_to_schema``) if the raw shape
        doesn't quite match. Returns ``None`` (never raises) whenever
        nothing resolves or nothing can be made to conform, so ``extract()``
        always falls back to its existing LLM/agentql/dom_rag heuristics.
        """
        try:
            ladder = self._get_fetch_ladder()
            fetch_result = await ladder.fetch_structured(target, sdk=self, schema=schema)
        except Exception as exc:  # noqa: BLE001 - any ladder failure just falls through
            logger.debug("extract: fetch-ladder structured-first check failed for %s: %s", target, exc)
            return None
        if fetch_result is None or fetch_result.provenance is None or fetch_result.data is None:
            return None
        if fetch_result.provenance.method not in ("cache", "api"):
            return None

        from .data.extract_validate import map_json_to_schema, validate_against_schema, coerce_to_schema
        from .data.provenance import attach_provenance

        mapped = map_json_to_schema(fetch_result.data, schema)
        ok, _errors = validate_against_schema(mapped, schema)
        if not ok:
            coerced = coerce_to_schema(mapped, schema)
            ok, _errors = validate_against_schema(coerced, schema)
            if ok:
                mapped = coerced
        if not ok:
            return None

        output: Dict[str, Any] = dict(mapped) if isinstance(mapped, dict) else {"result": mapped}
        output["browser_launched"] = False
        attach_provenance(output, fetch_result.provenance)
        return output

    @staticmethod
    def _json_schema_of(pydantic_model: Any) -> Dict[str, Any]:
        """The JSON-Schema dict for *pydantic_model*, v2 or v1.

        ``_extract_via_fetch_ladder`` and ``validate_against_schema`` speak
        JSON-Schema dicts; a Pydantic class is the other accepted spelling of
        the same thing. This is the one place that translates, mirroring the
        ``model_fields``/``__fields__`` fallback used elsewhere in this module.
        """
        for attr in ("model_json_schema", "schema"):  # v2, then v1
            method = getattr(pydantic_model, attr, None)
            if callable(method):
                try:
                    return method()
                except Exception:  # noqa: BLE001 - an unusable schema just means no fast path
                    return {}
        return {}

    @staticmethod
    def _is_document_result(fetch_result: Optional[Any]) -> bool:
        """True when a ladder result is a BINARY DOCUMENT (PDF/DOCX/XLSX/...)
        rather than an HTML page.

        This is the routing question ``extract()`` has to answer before it
        commits to a strategy: Chromium cannot render a PDF into a DOM, so
        every browser-based extraction path is guaranteed to fail on one. The
        marker is ``metadata["document_backend"]``, set by
        ``FetchLadder._document_result`` and by nothing else, so an HTML page
        can never accidentally satisfy it.
        """
        if fetch_result is None:
            return False
        metadata = getattr(fetch_result, "metadata", None) or {}
        return bool(metadata.get("document_backend"))

    # A schema writes `EmployeeName` / `employee_name`; the document writes
    # "Employee Name". Splitting a field name into its WORDS and rejoining them
    # with a short any-separator gap makes those one label instead of three.
    _LABEL_GAP = r"[^A-Za-z0-9]{0,3}"
    # What separates a label from its value: "Name: x", "Name = x", "Name | x",
    # "Name - x", or a tab/multi-space column gap in a de-tabulated PDF line.
    # A dash must have WHITESPACE ON BOTH SIDES: measured live on
    # arxiv.org/pdf/1706.03762, a bare `-` made "encoder-decoder" parse as the
    # label `encoder` with the value `decoder`, which is a compound word read as
    # a form field.
    _LABEL_SEPARATOR = re.compile(
        r"^([ \t]*[:=|·•]+[ \t]*|[ \t]+[–—-]+[ \t]+|\t+|[ \t]{2,})"
    )

    @staticmethod
    def _field_words(name: str) -> List[str]:
        """The words of a field name, lowercased -- ``EmployeeID`` -> ``["employee", "id"]``.

        camelCase/PascalCase is split as well as snake/kebab/spaced, because a
        schema identifier and the document's human label are the same label and
        only one of the two forms is ever written down.
        """
        words = re.findall(r"[A-Z]+(?![a-z])|[A-Za-z][a-z0-9]*|\d+", str(name))
        return [w.lower() for w in words if w]

    @classmethod
    def _field_label_pattern(cls, name: str) -> Optional["re.Pattern[str]"]:
        """The regex that finds *name* used AS A LABEL in document text, or None
        when the field name carries no word to look for."""
        words = cls._field_words(name)
        if not words:
            return None
        body = cls._LABEL_GAP.join(re.escape(w) for w in words)
        # Leading boundary only: `ID` must not match inside `VALID`, but a
        # document that writes "poverty rates" is still naming `poverty rate`,
        # so a trailing boundary would cost recall for no honesty gain.
        return re.compile(r"(?<![A-Za-z0-9])" + body, re.IGNORECASE)

    @classmethod
    def _value_for_field(
        cls,
        name: str,
        lines: Sequence[str],
        candidates: Sequence[int],
        other_labels: Sequence["re.Pattern[str]"],
    ) -> Optional[str]:
        """The ONE line-scoped value that belongs to *name*, or None.

        SW-DOC17: the previous rule joined every returned hit, so ``EmployeeName``
        came back as ``"EmployeeName: Dana Whitfield\\nEmployeeID: 44821\\n
        Department: Structural Engineering"`` -- three lines carrying two OTHER
        fields' values, presented as the employee's name. Same lie as dece2b9,
        narrower. Three rules, in order:

        1. ONE line, the best one -- a label match beats bare word overlap, so a
           neighbour that merely shares a word can never be appended.
        2. Narrowed to the text AFTER this field's label when a separator says
           where the value starts, and TRUNCATED at the next requested field's
           label, so a two-columns-on-one-line PDF row cannot leak either.
        3. A label with nothing after it is NOT a value. The value may sit on the
           next line (the ordinary PDF form layout), and is taken from there only
           when that line is not itself another requested field's label --
           otherwise None, because serving the field name back as its own value
           is the same silent wrongness one size smaller.
        """
        label = cls._field_label_pattern(name)
        tokens = {t for t in re.split(r"[^a-z0-9]+", name.lower()) if len(t) > 2}
        tokens |= {w for w in cls._field_words(name) if len(w) > 2}
        # No word to verify against means no way to tell this field's value from
        # any other line -- report silence rather than guess.
        if not tokens:
            return None

        # ⚠ UNDERSCORES FIRST, OR THIS IS INERT WHERE IT IS MOST NEEDED.
        # `goal_value_types` matches whole words and `_` IS a word character, so
        # `\bdate\b` never fires inside `publication_date`. MEASURED:
        #   publication_date -> []   "publication date" -> ['date']
        #   unit_price       -> []   "unit price"       -> ['price']
        #   item_count       -> []   "item count"       -> ['count']
        # Pydantic field names are snake_case BY CONVENTION. Normalised here and
        # not inside `goal_value_types`, whose other callers pass goal PROSE.
        from .text_scoring import VALUE_PATTERNS, goal_value_types

        implied = [
            vt
            for vt in goal_value_types(name.replace("_", " "))
            if vt in VALUE_PATTERNS
        ]
        # A NUMERIC field's value may be a BARE number. `VALUE_PATTERNS["price"]`
        # needs a currency symbol or decimal cents, so a salary written "128000"
        # fails it -- MEASURED: `Salary` lost its own value to this check, caught
        # by test_extract_fields_get_their_own_value. `count` is the generic
        # number pattern, so it is admitted as evidence for the numeric kinds.
        #
        # This does NOT re-open the mention hole: the banner that started all of
        # this ("Warning! ... Prices and ratings here were randomly assigned.")
        # contains no digit at all. And a DATE field stays strict -- a bare
        # number is not a date.
        if implied and set(implied) & {"price", "count", "quantity", "percent"}:
            implied = list(dict.fromkeys([*implied, "count"]))

        best: Optional[tuple] = None
        for i in candidates:
            if not 0 <= i < len(lines):
                continue
            line = lines[i]
            low = line.lower()
            hit = label.search(line) if label is not None else None
            present = sum(1 for t in tokens if t in low)
            # `_search_text_payload` deliberately falls back to a BOUNDED HEAD when
            # nothing matches, so an agent always has something to read. That is
            # right for a page read and fatal here -- it would hand every field the
            # same head again and rebuild the exact fabrication removed in dece2b9.
            # A line counts only if it actually mentions the field it claims to
            # answer.
            if hit is None and not present:
                continue
            # ...AND, when the field implies a value TYPE, only if the line
            # actually carries one. A MENTION IS NOT A VALUE: measured live, the
            # banner "Warning! ... Prices and ratings here were randomly
            # assigned." reached a typed `price: str`.
            #
            # ⚠ THIS IS A FILTER, NOT A VETO ON THE WINNER, and the difference is
            # the whole defect. Selection is by reading order among equal scores,
            # so on the real product page
            # books.toscrape.com/catalogue/a-light-in-the-attic_1000 the banner
            # (line 7) outranks "Price (excl. tax)£51.77" (line 13) -- a spec
            # table, whose `innerText` joins <th> and <td> with no separator.
            # Vetoing the winner returned None while the answer sat six lines
            # below and was already a candidate. Skipping non-carriers lets it win.
            if implied and not any(VALUE_PATTERNS[vt].search(line) for vt in implied):
                # UNLESS it is a bare label awaiting its value on the NEXT line
                # (rule 3 below, the ordinary form layout) -- that line carries no
                # value legitimately, and filtering it out would break it.
                bare_label = False
                if hit is not None:
                    after_hit = line[hit.end():]
                    separator_here = cls._LABEL_SEPARATOR.match(after_hit)
                    bare_label = (
                        separator_here is not None
                        and not after_hit[separator_here.end():].strip()
                        and not re.search(r"[A-Za-z0-9]", line[: hit.start()])
                    )
                if not bare_label:
                    continue
            score = (3.0 if hit is not None else 0.0) + present / len(tokens)
            if hit is not None and cls._LABEL_SEPARATOR.match(line[hit.end():]):
                score += 1.0
            if best is None or score > best[0]:
                best = (score, i, line, hit)
        if best is None:
            return None

        _, index, line, hit = best

        def _cut_at_other_label(text: str) -> str:
            """*text* up to the first OTHER requested field's label. Returned
            unstripped: the prose branch below re-joins it to the label it
            follows, and eating the space between them would fuse the two words."""
            end = len(text)
            for pattern in other_labels:
                found = pattern.search(text)
                if found is not None and found.start() < end:
                    end = found.start()
            return text[:end]

        if hit is None:
            return _cut_at_other_label(line).strip(" \t:=|-") or None

        after = line[hit.end():]
        separator = cls._LABEL_SEPARATOR.match(after)
        if separator is not None:
            value = _cut_at_other_label(after[separator.end():]).strip(" \t:=|-")
            if value:
                return value
            # Rule 3: the value continues on the NEXT line -- but ONLY when this
            # line held nothing except the label, the ordinary blank-form layout.
            # Anything else on the line means the label was mentioned in passing
            # and the neighbour below it is somebody else's sentence: measured
            # live, importing it turned "encoder-decoder" into the unrelated
            # paragraph underneath, which is this defect's own failure mode.
            standalone = not re.search(r"[A-Za-z0-9]", line[: hit.start()])
            following = lines[index + 1] if index + 1 < len(lines) else ""
            if standalone and following and not any(p.search(following) for p in other_labels):
                if label is None or not label.search(following):
                    return following.strip() or None
            return None
        # Prose ("Median household income was $74,580 in 2022"): there is no
        # separator saying where the value starts, so the sentence IS the value
        # -- one line, still truncated before any other requested field.
        #
        # The "a mention is not a value" rule lives in the candidate FILTER
        # above, not here: vetoing the winner returned None on a page whose next
        # candidate held the answer. One rule, one place.
        #
        # The prefix is kept ("The official poverty rate in 2022 was 11.5
        # percent" needs its opening words) UNLESS another requested field is
        # named in it, which means its value sits in there too: a de-tabulated
        # row reading "EmployeeID 44821  EmployeeName Dana" would otherwise hand
        # the name field the ID, which is this defect exactly.
        start = 0
        if any(p.search(line[: hit.start()]) for p in other_labels):
            start = hit.start()
        return (line[start: hit.end()] + _cut_at_other_label(after)).rstrip() or None

    @staticmethod
    def _rank_tools_for_goal(tools: Any, goal: Any) -> List[Any]:
        """Restore Head 4's goal ranking after the registry projection.

        MEASURED on mojeek's preferences page with the real C17c goal, by spying
        on the live compile:

            AFTER_RANK  ['click_search_results', ...]   <- the tool the goal NAMES
            FINAL       ['scroll_page', 'click_reflect_the_preferences_set', ...]
            tab position 30 of 55

        Head 4 ranks the named tool into position 0, and the driver is handed it
        at 30, behind ~35 footer links. `to_jit_tools` rebuilds the menu from
        `registry.list_descriptors()` -- registry order, which knows nothing
        about the goal -- so the ranking is computed on every mount and then
        discarded. The driver picks what it sees first, which is why C17c clicks
        `click_settings` and `click_reflect_the_preferences_set`.

        RE-ORDERS THE PROJECTION ONLY. `to_jit_tools`'s docstring states the
        registry is "the sole resolution/execution authority" and that the
        projection "must never be used to seed a registry"; re-ordering the
        registry would violate that, while re-ordering a compatibility mirror is
        exactly what a mirror is for.

        The ranking is NOT reimplemented: `tokenise_goal` and `ranking_tuple`
        are Head 4's owners and are reused. Sorting is STABLE, so equally
        relevant tools keep their original order and the menu does not churn
        between mounts. Nothing is dropped -- this only changes order.
        """
        items = list(tools or [])

        # A tool the page DECLARED via WebMCP sorts ahead of every tool inferred
        # from its DOM, whatever the goal ranking says: the author knows their
        # own site. Stable, so the goal ranking still orders each group.
        def _declared_first(seq: List[Any]) -> List[Any]:
            from . import webmcp as _webmcp
            return sorted(seq, key=lambda tool: 0 if _webmcp.is_webmcp_tool(tool) else 1)
        if not items:
            return _declared_first(items)
        try:
            from .heads.head4_schema import ranking_tuple, tokenise_goal
        except Exception:  # noqa: BLE001 - ordering is an optimisation, never fatal
            return _declared_first(items)
        goal_tokens = tokenise_goal(str(goal or ""))
        if not goal_tokens:
            # Nothing to rank by. Leave the order exactly as the projection had
            # it rather than shuffling on a uniform score of zero.
            return _declared_first(items)
        rankable = [item for item in items if isinstance(item, dict)]
        if not rankable:
            return _declared_first(items)
        others = [item for item in items if not isinstance(item, dict)]
        ranked = sorted(
            rankable,
            key=lambda tool: ranking_tuple(tool, goal_tokens),
            reverse=True,
        )
        return _declared_first(ranked) + others

    @staticmethod
    async def _open_page_if_action_creates_one(
        session: Dict[str, Any], action: str
    ) -> None:
        """Open a page when the action about to run is the one that CREATES it.

        `navigate` is in `_BROWSER_ACTIONS`, so the `page is None` guard at
        action_executor.py:2189 refuses it -- and navigate is what creates the
        page. It is told to call itself. MEASURED on the C20 goal: three tool
        calls, all refused, run ends `no_route` with `browser_launched: False`.
        That is why C19/C20/C21 fail INTERMITTENTLY -- a mount that happens to
        open with a page works, and one that opens browserless can never escalate.

        Only page-CREATING actions escalate. The page-REQUIRING ones keep their
        refusal, which now names navigate as the remedy -- and that advice only
        becomes true once navigate itself can run.

        `enclave.start()` is the owner and is reused, never re-implemented; it is
        idempotent as of bfc73c7, so this cannot double-launch the way attempt 1
        did (which cost C12 its pass). A launch failure is swallowed on purpose:
        the executor's own guard then refuses the action with a typed, retryable
        envelope, whereas an exception here would end the whole run.
        """
        if action not in _PAGE_CREATING_ACTIONS:
            return
        enclave = session.get("enclave") if isinstance(session, dict) else None
        if enclave is None or getattr(enclave, "page", None) is not None:
            return
        try:
            await enclave.start()
        except Exception as exc:  # noqa: BLE001 - refusal beats ending the run
            logger.debug("navigate could not open a page (%s); the executor will refuse it", exc)

    @staticmethod
    def _note_unfilled_fields(
        out: Dict[str, Any], field_names: Sequence[Any]
    ) -> Dict[str, Any]:
        """Name every requested field the extraction could not fill.

        ONE owner for "silence is reported rather than filled in", so the rule
        cannot drift between the routes that answer the same question. It was
        implemented only inside ``_fields_from_text`` (the no-LLM text route),
        so the LLM route at ``extract()`` returned a schema-shaped object that
        simply omitted the fields it had failed to find -- MEASURED live on
        arxiv.org/pdf/1706.03762 as ``extraction_incomplete=[]`` beside a
        fabricated ``UnicornColour``.

        A caller cannot tell "the page does not say" from "we did not look"
        unless the absence is named, and that distinction is the whole point.
        """
        # `not value` would be wrong here. The text route this rule came from
        # only ever held strings, but the LLM route fills booleans and numbers
        # too -- and `not False` and `not 0` are True, so a field the page really
        # answered "no"/"zero" would be reported as one we failed to find. That
        # is the same silent-wrongness defect pointed the other way. Only None
        # (or a blank string) means absent; False and 0 are ANSWERS.
        def _unfilled(value: Any) -> bool:
            if value is None:
                return True
            return isinstance(value, str) and not value.strip()

        missing = [field for field in field_names if _unfilled(out.get(field))]
        if missing:
            out["extraction_incomplete"] = missing
        return out

    @classmethod
    def _fields_from_text(cls, text: Optional[str], field_names: Sequence[Any]) -> Dict[str, Any]:
        """ONE VALUE PER FIELD, OR NONE -- NEVER THE SAME BLOB TWICE, AND NEVER
        ANOTHER FIELD'S VALUE.

        Each requested field is looked up on its own terms in *text*; a field
        the text does not support is ``None`` and is NAMED in the returned
        ``extraction_incomplete`` list, so silence is reported rather than
        filled in. This is the single owner of that rule for every no-LLM
        extraction path (the ``dom_rag_query`` fallback and the document
        route both call it), so the fabrication removed in dece2b9 cannot be
        rebuilt one path over.

        SW-DOC17 extends the same guard from "the value must mention the field"
        to "the value must be the field's OWN": the returned value is scoped to a
        SINGLE line and cut before any other requested field's label, because
        joining the retrieval's neighbouring hits handed ``EmployeeName`` the
        employee's ID and department under the name's name.
        """
        from .action_executor import ActionExecutor
        from .text_scoring import split_lines

        haystack = (text or "").strip()
        # The same line basis `_search_text_payload` indexes its hits against, so
        # a returned `line:{i}` path resolves to exactly the line it scored.
        lines = split_lines(haystack)
        names = [str(field) for field in field_names]
        labels: Dict[str, Optional["re.Pattern[str]"]] = {
            name: cls._field_label_pattern(name) for name in names
        }

        out: Dict[str, Any] = {}
        for field, name in zip(field_names, names):
            hits = (
                ActionExecutor._search_text_payload(haystack, name, limit=5)
                if haystack
                else []
            )
            candidates: List[int] = []
            for hit in hits:
                if not isinstance(hit, dict):
                    continue
                path = str(hit.get("path") or "")
                if path.startswith("line:") and path[5:].isdigit():
                    candidates.append(int(path[5:]))
                else:  # `_search_text_payload`'s unsplittable-payload shape
                    raw = str(hit.get("value", "")).strip()
                    if raw in lines:
                        candidates.append(lines.index(raw))
            other_labels = [
                pattern
                for other, pattern in labels.items()
                if other != name and pattern is not None
            ]
            value = cls._value_for_field(name, lines, candidates, other_labels)
            out[field] = value or None
        return cls._note_unfilled_fields(out, field_names)

    async def _fetch_document_via_ladder(
        self, target: str, *, authenticated: bool = False,
    ) -> Optional[Any]:
        """Cache/static-only document fetch (never api, never browser),
        reused by both ``scrape()``'s structured-first fast path
        (``_scrape_via_fetch_ladder``) and ``extract()``'s LLM rung so real
        page content can feed the LLM prompt without paying for a browser
        session whenever the ladder can already serve the page (e.g.
        server-rendered HTML). Returns ``None`` (never raises) for a
        JS/SPA page or any fetch failure.

        Task 13b: a genuine ``"static"`` hit (a fresh, live network fetch --
        never a ``"cache"`` hit, which would just re-stamp the snapshot's
        ``updated_at`` and defeat the freshness gate's TTL) populates the
        Head 8 content-snapshot cache via ``_cache_scrape_snapshot`` so the
        *next* fetch of this URL can hit ``FetchLadder._from_cache``
        instead of re-fetching -- the amortized-speed win. This is the one
        seam every non-authenticated document fetch flows through
        (``_scrape_via_fetch_ladder`` no longer duplicates the ladder call
        itself), so populating it here covers both call sites.

        Task 17: *authenticated* is threaded straight through from the
        caller to ``_cache_scrape_snapshot`` (in addition to callers already
        gating on ``authenticated is False`` before ever reaching this
        method) so the cache-populate call itself carries its own
        belt-and-suspenders guard rather than relying solely on upstream
        gating.

        Z8: ...and to ``FetchLadder.fetch_document`` itself, which it was NOT.
        The flag reached ``_cache_scrape_snapshot`` and was dropped on the
        floor for the ladder call one line above it, so the ladder was told
        every fetch was anonymous however the caller described it. MEASURED
        while fixing, and both worth writing down because they bound what
        this line does and does not buy:

        * no rung BODY in ``fetch_ladder.py`` reads ``authenticated`` today --
          it appears there only in the six rung signatures and the three
          forwarding calls -- so passing it does NOT yet suppress the reader
          proxy for an authenticated URL. Suppressing that rung is not
          reachable from here at all: the rung sequence is fixed inside
          ``fetch_document`` and ``FetchLadder()`` takes no rung-selection
          argument. It belongs to the ladder, not to this seam.
        * no in-package caller reaches this method with ``True`` today --
          ``extract`` (:3341), ``scrape``'s fast-path gate (:3489) and :4283
          all gate on ``not authenticated`` first. THAT gate, not this flag,
          is what actually keeps a private URL away from the reader proxy.

        So this is the contract, not a live disclosure fix: the seam now tells
        the ladder what it was told, so the day a rung honours the flag -- or
        the day a caller stops pre-gating -- the truth is already arriving.
        An argument silently dropped is the exact shape of a guard that looks
        present and is not.
        """
        try:
            ladder = self._get_fetch_ladder()
            result = await ladder.fetch_document(target, sdk=self, authenticated=authenticated)
        except Exception as exc:  # noqa: BLE001 - any ladder failure just falls through
            logger.debug("extract: fetch-ladder document fetch failed for %s: %s", target, exc)
            return None
        if (
            result is not None
            and result.provenance is not None
            and result.provenance.method == "static"
            # A file on disk has no HTTP freshness signal and the user can edit
            # it between two reads, so caching it would serve yesterday's copy
            # with no way to notice. The local rung is already free.
            and not result.metadata.get("local_file")
        ):
            self._cache_scrape_snapshot(target, result.markdown, authenticated=authenticated)
        return result

    def _cache_scrape_snapshot(
        self, url: str, content_text: Optional[str], *, authenticated: bool = False,
    ) -> None:
        """Task 13b: populate the Head 8 content-snapshot cache after a
        successful, non-authenticated structured-first document fetch (the
        fetch ladder's static rung) so a repeat fetch of the same URL can
        hit ``FetchLadder._from_cache`` instead of re-fetching.

        Safety gates (all fail closed -- any doubt means "do not cache"):

        - Belt-and-suspenders auth guard (Task 17): *authenticated* must be
          passed explicitly ``True`` by any caller that fetched the content
          under an authenticated/signed session. When ``True``, this method
          refuses to persist -- unconditionally, before any other check --
          so authenticated/secret-bearing content can NEVER be cached
          cross-tenant even if a future call site forgets to pre-gate the
          ladder fast path itself on ``authenticated is False``. This is
          IN ADDITION to (not a replacement for) the existing call-site
          gating and the secret-content heuristic below.
        - Gated behind ``config.archive_cache_scrapes`` (default True; env
          ``HYDRA_ARCHIVE_CACHE_SCRAPES``) so a deployment can opt out
          entirely.
        - Redaction-safe: reuses the existing
          ``KnowledgeArchive._memory_payload_has_secret`` guard (the same
          heuristic that already gates other H8 web-memory writes) --
          content that looks like it carries a secret/credential is never
          persisted.
        - Tenant-scoped via ``self._archive_tenant()`` (Task 12), so a
          cached snapshot from one tenant is never visible to another.

        Never raises: this is a best-effort optimization, not part of the
        caller's success contract -- any archive failure is swallowed.
        """
        if authenticated:
            logger.debug("scrape: cache-populate refused for %s (authenticated fetch)", url)
            return
        if not content_text:
            return
        if not bool(getattr(self.config, "archive_cache_scrapes", True)):
            return
        try:
            if self.archive._memory_payload_has_secret(content_text):
                logger.debug("scrape: cache-populate skipped for %s (secret-looking content)", url)
                return
            parsed = urllib.parse.urlparse(url)
            domain = parsed.netloc or url
            tenant = self._archive_tenant()
            existing_profile = self.archive.get_profile(domain, tenant=tenant)
            if existing_profile:
                self.archive.save_profile(
                    domain=domain,
                    fingerprint_hash=existing_profile.get("fingerprint_hash", ""),
                    axtree=existing_profile.get("axtree") or {},
                    jit_tools=existing_profile.get("jit_tools") or [],
                    discovered_apis=existing_profile.get("discovered_apis") or [],
                    content_text=content_text,
                    capabilities=existing_profile.get("capabilities"),
                    route_plan=existing_profile.get("route_plan"),
                    probe_memory=existing_profile.get("probe_memory"),
                    tenant=tenant,
                    content_url=url,
                )
            else:
                self.archive.save_profile(
                    domain=domain,
                    fingerprint_hash="",
                    axtree={},
                    jit_tools=[],
                    discovered_apis=[],
                    content_text=content_text,
                    tenant=tenant,
                    content_url=url,
                )
        except Exception as exc:  # noqa: BLE001 - best-effort cache population, never fatal
            logger.debug("scrape: cache-populate failed for %s: %s", url, exc)

    # ── Utility browser methods (all with C1 try/finally guards) ─────────────

    @contextlib.asynccontextmanager
    async def _with_page(
        self,
        target: str,
        goal: str = "utility",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
    ):
        """Async context manager that creates a session, navigates to *target*,
        yields the Playwright page, then tears the session down regardless of
        whether the body raised an exception.

        Compliance: if the session enclave exposes ``check_navigation_allowed``
        and it returns *False* while ``config.respect_robots`` is *True*, a
        ``PermissionError`` is raised before any navigation takes place.

        Usage::

            async with self._with_page("https://example.com") as (page, session_id):
                content = await page.evaluate("document.body.innerText")
        """
        session_id = str(uuid.uuid4())
        parsed = urllib.parse.urlparse(target)
        full_url = target if parsed.scheme else f"https://{target}"

        session = await self.kernel.create_session(
            session_id, target, goal, "stealth",
            cdp_url=cdp_url, browserbase_api_key=browserbase_api_key,
        )
        if not isinstance(getattr(self.kernel, "sessions", None), dict):
            self.kernel.sessions = {}
        session.setdefault("session_id", session_id)
        session.setdefault("target", target)
        session.setdefault("goal", goal)
        session.setdefault("state", SessionState.INIT)
        session.setdefault("history", [])
        self.kernel.sessions.setdefault(session_id, session)
        context = HydraExecutionContext(session_id=session_id, target=target, goal=goal)
        context.transition("prepare")
        context.select_route("browser_control", reason="utility page")
        session["execution_context"] = context
        try:
            context.transition("launch")
            page = await session["enclave"].start()
            self._refresh_session_fingerprint_report(session)
            context.mark_browser_launched(True)
            session["camouflage"] = self._camouflage_factory()
            self._mark_h5_active(session, context)
            await self.kernel.transition_state(session_id, SessionState.DISCOVERING)
            context.transition("discovering")

            # P4 compliance: honour robots.txt / authorized-use check if the
            # enclave exposes the helper.  Be defensive — skip if absent.
            check_fn = getattr(session["enclave"], "check_navigation_allowed", None)
            if check_fn is not None:
                try:
                    allowed = await check_fn(full_url)
                    if not allowed and self.config.respect_robots:
                        raise PermissionError(
                            f"Navigation to {full_url!r} is disallowed by robots policy."
                        )
                except PermissionError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "check_navigation_allowed raised unexpectedly for %s: %s — skipping check",
                        full_url, exc,
                    )

            await self._execute_browser_navigation(page, session_id, full_url)

            yield page, session_id
        finally:
            try:
                if self.kernel.sessions.get(session_id, {}).get("state") != SessionState.TEARDOWN:
                    await self.kernel.transition_state(session_id, SessionState.TEARDOWN)
            except Exception:
                pass
            camouflage = session.get("camouflage")
            aclose = getattr(camouflage, "aclose", None) if camouflage is not None else None
            if callable(aclose):
                try:
                    # Bounded: a hung background peer-verification check
                    # (e.g. one calling into a page/context that is about to
                    # be closed below) must never leak past this session's
                    # teardown into a later call within the same process.
                    await asyncio.wait_for(aclose(), timeout=10.0)
                except Exception:
                    pass
            try:
                await session["enclave"].close()
            except Exception:
                pass
            deleted = await self.kernel.delete_session(session_id)
            context.mark_terminal(
                kernel_state=SessionState.TEARDOWN,
                session_open=not bool(deleted),
            )

    async def export_to_langchain(self, target: str, cdp_url: Optional[str] = None, browserbase_api_key: Optional[str] = None):
        """Exports page content as a LangChain Document."""
        try:
            from langchain_core.documents import Document
        except ImportError:
            raise ImportError("langchain_core is required: pip install langchain-core")

        session_id_ref: List[str] = []
        async with self._with_page(target, "Export", cdp_url=cdp_url, browserbase_api_key=browserbase_api_key) as (page, session_id):
            session_id_ref.append(session_id)
            from .action_executor import ActionExecutor
            content = await ActionExecutor.page_text(page)
            title = await page.title()

        return Document(page_content=content, metadata={"source": target, "title": title, "hydra_session": session_id_ref[0]})

    async def export_to_pydantic(
        self,
        target: str,
        pydantic_model: Any,
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        authenticated: bool = False,
    ):
        """Extract structured data from a page into a Pydantic model.

        Args:
            target: URL to extract from.
            pydantic_model: Pydantic ``BaseModel`` subclass to populate.
            cdp_url: Optional CDP remote-debugging endpoint.
            browserbase_api_key: Optional Browserbase API key.
            authenticated: When true, prepare Head 6 scoped credentials for
                the target and redact signer-owned values before model
                construction.

        Returns:
            An instance of ``pydantic_model`` populated from semantic page
            extraction.

        Raises:
            ImportError: If Pydantic is unavailable.
            ValueError: If ``pydantic_model`` is not a BaseModel subclass.
        """
        try:
            from pydantic import BaseModel
        except ImportError:
            raise ImportError("pydantic is required: pip install pydantic")

        if not issubclass(pydantic_model, BaseModel):
            raise ValueError("pydantic_model must be a subclass of pydantic.BaseModel")

        parsed = urllib.parse.urlparse(target)
        full_url = target if parsed.scheme else f"https://{target}"

        # ROUTE BY CONTENT TYPE BEFORE COMMITTING TO A BROWSER.
        # The `_with_page` below was UNCONDITIONAL, so `extract(<pdf url>, Model)`
        # navigated Chromium at a binary document and died with
        # BrowserNavigationError -- while the fetch ladder, one call away, already
        # parses that same PDF into text. A document is not a page; there is no DOM
        # to semantically extract from and never will be.
        # Authenticated extraction keeps the browser: H6 credential signing runs
        # inside the page session and the ladder's plain GET carries none of it.
        if not authenticated:
            # A TYPED SCHEMA DESERVES THE API RUNG AS MUCH AS AN UNTYPED ONE.
            # `extract()` dispatches a BaseModel here at :4249 and RETURNS, so
            # its structured-first fast path at :4266 is in the dict-only branch
            # below and never runs for a Pydantic model. The same URL and the
            # same fields therefore resolved for free through the api rung when
            # the caller passed a dict, and launched a browser to fail when the
            # caller passed the typed, documented API. MEASURED on
            # api.github.com/repos/python/cpython: Chromium navigated at raw
            # JSON, the DOM matcher returned "Not found" per field, and the call
            # raised `Field required [input_value={}]`.
            #
            # `_extract_via_fetch_ladder` (:2678) is the named owner -- cache/api
            # rungs only, no LLM, no browser, `None` rather than an exception --
            # so this wires the typed path into the owner the untyped path
            # already uses. It returns None unless the payload validates against
            # the WHOLE schema, required fields included, so an ordinary HTML
            # page still falls through to the browser exactly as before.
            structured = await self._extract_via_fetch_ladder(
                full_url, self._json_schema_of(pydantic_model)
            )
            if structured is not None:
                fields = getattr(pydantic_model, "model_fields", None)
                if fields is None:  # pydantic v1
                    fields = getattr(pydantic_model, "__fields__", {})
                # `_extract_via_fetch_ladder` attaches `browser_launched` and a
                # provenance record to its dict. Splatting bookkeeping into a
                # caller's model is how reuse turns into a bug, so take only
                # what the model declared.
                return pydantic_model(**{k: v for k, v in structured.items() if k in fields})

            document = await self._fetch_document_via_ladder(full_url)
            if self._is_document_result(document):
                model_fields = getattr(pydantic_model, "model_fields", None)
                if model_fields is None:  # pydantic v1
                    model_fields = getattr(pydantic_model, "__fields__", {})
                extracted = self._fields_from_text(
                    getattr(document, "markdown", None), list(model_fields.keys())
                )
                incomplete = extracted.pop("extraction_incomplete", [])
                try:
                    return pydantic_model(**extracted)
                except Exception as exc:
                    # The document genuinely does not state these fields. Say so by
                    # name; a plausible-looking model built from nothing is the one
                    # outcome worse than this error.
                    raise ValueError(
                        f"extract: {full_url} is a document that does not state "
                        f"required field(s) {incomplete!r}; refusing to fabricate them"
                    ) from exc

        async with self._with_page(target, "Extract Pydantic", cdp_url=cdp_url, browserbase_api_key=browserbase_api_key) as (page, _session_id):
            signer = None
            if authenticated:
                def _prepare_authenticated_extract(request_signer):
                    request_signer.sign_headers(full_url)
                    return request_signer

                signer = self.vault.use_credentials(
                    {"url": full_url, "session": _session_id},
                    _prepare_authenticated_extract,
                )
            fields = getattr(pydantic_model, "model_fields", getattr(pydantic_model, "__fields__", {}))
            queries = list(fields.keys())

            from .action_executor import ActionExecutor

            page_text = await ActionExecutor.page_text(page)
            if signer is not None:
                page_text = signer.redact(page_text)

        # THE SAME OWNER AND THE SAME REFUSAL AS THE DOCUMENT RUNG ABOVE.
        # This rung used to feed `JS_SEMANTIC_EXTRACT` straight into
        # `pydantic_model(**...)`, so one function refused to fabricate on one
        # path and fabricated on the other, twenty lines apart. MEASURED live on
        # https://books.toscrape.com/ with a Book(title, price, ...) model:
        # `title` came back empty and `price` came back as HUNDREDS of chars of
        # the whole listing -- the matcher's `nextElementSibling` rule had stolen
        # the <li> holding the rest of the page -- and it VALIDATED.
        return self._typed_fields_or_refuse(
            page_text, pydantic_model, queries, full_url
        )

    def _typed_fields_or_refuse(
        self,
        text: Optional[str],
        pydantic_model: Any,
        field_names: Sequence[Any],
        source: str,
    ) -> Any:
        """Build *pydantic_model* from *text*, or refuse and name what is missing.

        One owner for both of `export_to_pydantic`'s rungs. `_fields_from_text`
        already declares itself "the single owner of that rule for every no-LLM
        extraction path", and its contract is exactly what a typed field needs:
        ONE value per field or None, scoped to a single line and cut before any
        other field's label, with the unfilled fields NAMED.

        ⚠ THIS REFUSES WHERE THE BROWSER RUNG USED TO ANSWER, and that is the
        point. A bare listing carries no field labels, so nothing resolves and
        the caller gets a ValueError naming the fields instead of an excerpt of
        the page inside `price`. Serve nothing rather than garbage.
        """
        extracted = self._fields_from_text(text, list(field_names))
        incomplete = extracted.pop("extraction_incomplete", [])
        try:
            return pydantic_model(**extracted)
        except Exception as exc:
            raise ValueError(
                f"extract: {source} does not state required field(s) "
                f"{incomplete!r}; refusing to fabricate them"
            ) from exc

    async def agentql_query(self, target: str, queries: List[str], cdp_url: Optional[str] = None, browserbase_api_key: Optional[str] = None) -> Dict[str, str]:
        """AgentQL-style semantic query against a live page."""
        async with self._with_page(target, "AgentQL Query", cdp_url=cdp_url, browserbase_api_key=browserbase_api_key) as (page, _session_id):
            from .action_executor import ActionExecutor

            executor = object.__new__(ActionExecutor)
            result = await executor._semantic_extract(page, {"queries": list(queries)})

        # QUOTES, NEVER ANSWERS -- the same contract the driver-facing tool was
        # ruled onto, because this is `extract()`'s no-LLM-key fallback, i.e. the
        # ZERO-CONFIG path a stranger cloning the repo gets. It ran the substring
        # matcher, which scored hit=0 of 6 on five real sites and returned a
        # stolen sibling for one of them. A query the page does not state now
        # omits its key rather than carrying a sentinel or someone else's text.
        return dict(result.get("extracted_data") or {})

    async def dom_rag_query(self, target: str, query: str, top_k: int = 3, cdp_url: Optional[str] = None, browserbase_api_key: Optional[str] = None) -> List[str]:
        """LaVague-inspired: Returns top-k semantically relevant DOM chunks for a query."""
        async with self._with_page(target, "DOM RAG", cdp_url=cdp_url, browserbase_api_key=browserbase_api_key) as (page, _session_id):
            tree_results = await self.compiler.compile_tree(page)
            markdown_text = self.compiler.to_markdown(tree_results["simplified"])
            chunks = self.archive.rag_query(markdown_text, query, top_k=top_k)

        return chunks

    async def annotate_and_screenshot(self, target: str, image_path: str, cdp_url: Optional[str] = None, browserbase_api_key: Optional[str] = None) -> Dict[str, str]:
        """Skyvern-inspired: Draws numbered bounding boxes, saves screenshot, returns ID mapping."""
        async with self._with_page(target, "Annotate", cdp_url=cdp_url, browserbase_api_key=browserbase_api_key) as (page, _session_id):
            from .action_executor import JS_VISUAL_MARK
            mapping = await page.evaluate(JS_VISUAL_MARK)
            await page.screenshot(path=image_path)

        return mapping

    # ── Canonical unified data API ────────────────────────────────────────────

    async def scrape(
        self,
        target: str,
        formats: Tuple[str, ...] = ("markdown", "prose", "links", "metadata"),
        cdp_url: Optional[str] = None,
        authenticated: bool = False,
    ) -> Dict[str, Any]:
        """Single-page scrape: returns a dict containing any combination of
        ``markdown``, ``links``, ``metadata``, and ``html`` depending on what
        is requested in *formats*.

        Composition: ``_with_page`` + Head 2 ``to_markdown`` + Head 1 metadata.
        Compliance: robots.txt and rate-limiting are enforced by ``_with_page``
        via the enclave's ``check_navigation_allowed`` helper.

        Parameters
        ----------
        target:
            Fully-qualified URL (or bare domain) to scrape.
        formats:
            Tuple of output format keys to include in the returned dict.
            Supported values: ``"prose"`` (Readable prose markdown — the
            Firecrawl-equivalent LLM-ready format, included by default),
            ``"markdown"`` (compact AXTree outline), ``"links"``,
            ``"metadata"``, ``"html"``, ``"tables"`` (the typed
            ``data.table_model.Table`` model as plain dicts -- exact row/column
            counts, the header row, every row verbatim, plus a ``numeric`` view
            of the columns that state numbers), and ``"csv"`` (one RFC 4180
            document per table).
        cdp_url:
            Optional CDP remote-debugging endpoint to use instead of
            launching a local browser.
        authenticated:
            When ``True``, asks Head 6 to prepare scoped request credentials
            for the target URL and redacts signer-owned secret values from the
            returned scrape payload.

        Returns
        -------
        dict
            Keys are the requested *formats*.  Always includes ``url`` and
            ``cache_hit`` (``False`` for a live scrape).
        """
        from .data.fetch_ladder import names_a_local_file

        formats_set = set(formats)
        parsed = urllib.parse.urlparse(target)
        # A schemeless target is a bare domain -- UNLESS it is an absolute path
        # on this machine, in which case prefixing https:// produced
        # `https:///home/me/q3.pdf` and lost the file the user asked to read.
        full_url = (
            target if (parsed.scheme or names_a_local_file(target)) else f"https://{target}"
        )

        # Task 13: structured-first fast path. Tries the fetch ladder's
        # cache/static rungs (never api, never browser) before paying for a
        # full Playwright session -- the browser stays the LAST resort.
        # Skipped for authenticated scrapes (the ladder's plain GET carries
        # no H6 credentials/signing) and for any format the ladder cannot
        # itself produce (e.g. "prose", which needs Head 2's AXTree-derived
        # readable-prose renderer). Any failure (network, robots-disallow,
        # parsing) falls through to the unchanged browser path below.
        # "prose" is admitted here but honoured only for a binary DOCUMENT (the
        # fast path returns None for anything else, so an HTML page still gets
        # Head 2's renderer). MEASURED: `scrape(<pdf url>)` with the DEFAULT
        # formats -- which include "prose" -- was excluded by this gate, sent to
        # a browser that cannot render a PDF to an AXTree, and raised
        # BrowserNavigationError. For a document the browser is not a fallback.
        if not authenticated and formats_set <= {
            "markdown", "links", "metadata", "html", "prose", "tables", "csv",
        }:
            fast = await self._scrape_via_fetch_ladder(full_url, formats_set, authenticated=authenticated)
            if fast is not None:
                return fast

        result: Dict[str, Any] = {"url": target, "cache_hit": False}

        async with self._with_page(target, "scrape", cdp_url=cdp_url) as (page, _sid):
            signer = None
            if authenticated:
                def _prepare_authenticated_scrape(request_signer):
                    request_signer.sign_headers(full_url)
                    return request_signer

                signer = self.vault.use_credentials(
                    {"url": full_url, "session": _sid},
                    _prepare_authenticated_scrape,
                )

            # Bug #4(b): a default-format scrape() (formats includes "prose")
            # never takes the fetch ladder's fast path (see the gate above),
            # so THIS is the browser entry point quotes.toscrape.com/js-delayed/
            # -style artificial-JS-delay pages actually hit. Navigation
            # already waited for networkidle; that alone is not enough for
            # content injected by a setTimeout with no further network
            # activity, so wait a bounded amount longer for the body to
            # render past a bare boilerplate shell before extracting.
            from .data.fetch_ladder import wait_for_rendered_content

            await wait_for_rendered_content(page)

            if "html" in formats_set:
                result["html"] = await page.content()

            if "markdown" in formats_set or "links" in formats_set or "prose" in formats_set:
                tree_results = await self.compiler.compile_tree(page)
                simplified = tree_results["simplified"]
                
                if "fingerprint" in tree_results:
                    domain = urllib.parse.urlparse(target).netloc or target
                    result["drift_detected"] = self.archive.check_drift(domain, tree_results["fingerprint"])

                if "markdown" in formats_set:
                    result["markdown"] = self.compiler.to_markdown(simplified)

                if "prose" in formats_set:
                    # Readable prose markdown (Firecrawl/Playwright-MCP-style),
                    # distinct from the AXTree outline emitted by to_markdown.
                    # C-F2: harvest a text->href map from the DOM so prose links
                    # render real URLs (the AXTree has no href). Best-effort.
                    links_map = {}
                    try:
                        pairs = await page.evaluate(
                            "() => Array.from(document.querySelectorAll('a[href]'))"
                            ".map(a => [(a.innerText || a.textContent || '').trim(), a.href])"
                            ".filter(p => p[0] && p[1].startsWith('http'))"
                        )
                        links_map = {t: h for t, h in (pairs or [])}
                    except Exception:
                        links_map = {}
                    result["prose"] = self.compiler.to_prose_markdown(simplified, links_map=links_map)

            if "links" in formats_set:
                result["links"] = await self.executor._extract_links(page)

            if "metadata" in formats_set:
                title = await page.title()
                # THE SAME PRODUCER as the browserless static rung (REG-READ33).
                # The head contract -- description/og_title/og_description/
                # og_image/canonical/language -- is stated once, in
                # `extract_page_metadata`, so the two rungs cannot report
                # different fields for the same page. The JS below still runs
                # and still wins where it has a value, because it reads the
                # LIVE DOM (script-injected tags, computed lang) rather than a
                # serialization; it can only add, never subtract.
                from .data.fetch_ladder import extract_page_metadata

                dom_html = result.get("html")
                if not isinstance(dom_html, str):
                    try:
                        dom_html = await page.content()
                    except Exception as exc:  # noqa: BLE001 - no DOM: JS still runs
                        logger.debug("scrape: metadata DOM read failed for %s: %s", full_url, exc)
                        dom_html = ""
                meta: Dict[str, Any] = extract_page_metadata(dom_html, full_url)
                meta_js = """() => {
                    const get = (sel) => {
                        const el = document.querySelector(sel);
                        return el ? (el.getAttribute('content') || el.getAttribute('href') || '') : '';
                    };
                    return {
                        description: get('meta[name="description"]') || get('meta[property="og:description"]'),
                        og_title: get('meta[property="og:title"]'),
                        og_description: get('meta[property="og:description"]'),
                        og_image: get('meta[property="og:image"]'),
                        canonical: get('link[rel="canonical"]') || get('meta[property="og:url"]'),
                        language: document.documentElement.lang || ''
                    };
                }"""
                live_meta = await page.evaluate(meta_js)
                for key, value in (live_meta or {}).items():
                    if not value:
                        continue
                    meta[key] = (
                        urllib.parse.urljoin(full_url, value)
                        if key in ("canonical", "og_image")
                        else value
                    )
                meta["title"] = title or meta.get("title", "")
                result["metadata"] = meta

            if formats_set & {"tables", "csv"}:
                # THE SAME PRODUCER, over the browser's DOM. A page that only
                # renders its table after JS must not lose the model just
                # because the static rung could not see it -- and reusing
                # `_HTMLToMarkdown` here is what keeps colspan/rowspan
                # expansion identical on both paths instead of growing a
                # second, subtly different table parser.
                from .data.fetch_ladder import _HTMLToMarkdown

                parsed_tables: list = []
                try:
                    parser = _HTMLToMarkdown(base_url=full_url)
                    parser.feed(await page.content())
                    parser.close()
                    parsed_tables = parser.tables
                except Exception as exc:  # noqa: BLE001 - unparsable DOM: no tables
                    logger.debug("scrape: table parse failed for %s: %s", full_url, exc)
                _emit_table_formats(result, formats_set, parsed_tables)

            result["browser_launched"] = True
            from .data.provenance import Provenance as _Provenance
            result["provenance"] = _Provenance(
                method="browser", source_url=full_url, fetched_at=time.time(), engine="chromium",
            ).as_dict()

            if signer is not None:
                result["auth"] = {
                    "authenticated": True,
                    "source": "H6",
                    **signer.redacted_metadata(),
                }
                result = signer.redact(result)

        return result

    # NOTE: `_emit_table_formats` is a module-level function defined above this
    # class -- it is pure, and BOTH the fetch-ladder fast path below and the
    # browser path above call it, so the two never drift.

    async def _scrape_via_fetch_ladder(
        self, full_url: str, formats_set: set, *, authenticated: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Task 13 scrape() fast path: cache/static rungs only, never api or
        browser. Returns ``None`` (never raises) when neither rung resolves
        or the resolved rung is not one of "cache"/"static", so the caller
        always falls back to the unchanged browser-based flow.
        """
        try:
            fetch_result = await self._fetch_document_via_ladder(full_url, authenticated=authenticated)
        except Exception as exc:  # noqa: BLE001 - any ladder failure just falls through
            logger.debug("scrape: fetch-ladder fast path failed for %s: %s", full_url, exc)
            return None
        if fetch_result is None or fetch_result.provenance is None:
            return None
        method = fetch_result.provenance.method
        if method not in ("cache", "static"):
            return None
        # Readable prose for an HTML page is Head 2's AXTree rendering, which no
        # ladder rung produces -- so only a binary document, which a browser
        # cannot render at all, may be served prose from here.
        is_document = bool((fetch_result.metadata or {}).get("document_backend"))
        if "prose" in formats_set and not is_document:
            return None

        from .data.provenance import attach_provenance

        out: Dict[str, Any] = {
            "url": full_url,
            "cache_hit": method == "cache",
            "browser_launched": False,
        }
        if "markdown" in formats_set:
            out["markdown"] = fetch_result.markdown or ""
        if "prose" in formats_set:
            # A document's prose IS its extracted text; there is no second,
            # more-readable rendering of it to produce.
            out["prose"] = fetch_result.markdown or ""
        if "links" in formats_set:
            out["links"] = fetch_result.links or []
        if "metadata" in formats_set:
            out["metadata"] = fetch_result.metadata or {}
        if "html" in formats_set:
            out["html"] = fetch_result.content_html or ""
        _emit_table_formats(out, formats_set, getattr(fetch_result, "tables", None))
        attach_provenance(out, fetch_result.provenance)
        return out

    async def replay(
        self,
        trace_id: str,
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        *,
        freshness_checker: Optional[Any] = None,
        cached_validators: Optional[Any] = None,
        url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Replay an execution trace deterministically by its ID.

        Fetches the trace from the Knowledge Archive, verifies it is marked
        as `replay_safe`, and sequentially re-executes the action steps
        against the target domain.

        Task 12 (H8 live web memory) read-time gate: passing
        ``freshness_checker`` (a ``hydra_aci.memory.freshness.
        FreshnessChecker``) additionally requires ``archive.is_replay_fresh``
        to confirm the trace is still live (conditional probe against
        *url*, defaulting to ``https://{domain}/``) AND re-passes
        ``self.verifier`` (a ``TraceVerifier``) at read time — closing
        CRITICAL GAPS (1)/(2)/(3) from the Task 12 findings (a warm replay
        previously trusted the stored ``replay_safe``/``verification_status``
        columns alone, with no live liveness check and no production
        caller). Omitting ``freshness_checker`` (the default) leaves this
        method's prior stored-column-only behavior completely unchanged.
        """
        trace = self.archive.get_trace_by_id(trace_id)
        if not trace:
            raise ValueError(f"Trace {trace_id} not found in archive.")
        if not trace.get("replay_safe"):
            raise ValueError(f"Trace {trace_id} is not marked replay_safe.")

        target = trace["domain"]
        goal = f"Replay trace {trace_id}: {trace.get('goal', '')}"
        action_sequence = trace.get("action_sequence", [])

        if freshness_checker is not None:
            fresh = self.archive.is_replay_fresh(
                target,
                current_fingerprint=trace.get("trace_fingerprint_hash"),
                tenant=self._archive_tenant(),
                freshness_checker=freshness_checker,
                url=url or f"https://{target}/",
                cached_validators=cached_validators,
                verifier=self.verifier,
            )
            if not fresh:
                return {
                    "trace_id": trace_id,
                    "success": False,
                    "error": "replay denied: trace failed read-time freshness/re-verification gate",
                    "steps": [],
                }

        result = await self._replay_action_sequence(
            target,
            goal,
            action_sequence,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
        )
        return {"trace_id": trace_id, **result}

    async def _replay_action_sequence(
        self,
        target: str,
        goal: str,
        action_sequence: List[Dict[str, Any]],
        *,
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Shared read-only trace-replay executor.

        Policy-gates every step (mutation/consequential actions are denied
        outright via ``_replay_step_policy``), then opens one governed
        session and re-executes the sequence against a real capability
        registry. Factored out of ``replay()`` (replay-by-trace-id) so the
        Task 12 Wave 3 replay fast path (``execute()`` ->
        ``_try_replay_fast_path``) shares the exact same execution + read-
        only policy implementation instead of duplicating it.

        Returns ``{"success": bool, "steps": [...]}`` (plus ``"error"`` when
        a step is policy-denied before any session opens). Never includes a
        ``trace_id`` -- callers merge their own identifying keys in.
        """
        for step in action_sequence:
            replay_decision = self._replay_step_policy(step, None)
            if not replay_decision["allowed"]:
                return {
                    "success": False,
                    "error": replay_decision["error"],
                    "steps": [],
                }

        # A trace whose every step is a structured (non-browser) action replays
        # WITHOUT launching a browser -- this IS the amortized-replay promise
        # ("the second run is instant"): a structured ``mount`` rebuilds the
        # capability registry from the surfaces the site advertises and the
        # steps re-issue against it. Only fall back to a full browser session
        # when a step genuinely needs the live page (click/type/navigate/...).
        def _step_action(step: Dict[str, Any]) -> str:
            raw_meta = step.get("meta")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            return str(step.get("action") or meta.get("action") or "")

        structured_only = bool(action_sequence) and all(
            _step_action(step) in _STRUCTURED_REPLAY_ACTIONS for step in action_sequence
        )

        if structured_only:
            mounted = await self.mount(target, goal=goal, cdp_url=cdp_url)
            session_id = str(mounted["session_id"])
            try:
                results = await self._replay_steps(session_id, action_sequence, browserless=True)
            finally:
                await self.close_session(session_id)
        else:
            async with self._with_page(
                target, goal, cdp_url=cdp_url, browserbase_api_key=browserbase_api_key
            ) as (page, session_id):
                results = await self._replay_steps(session_id, action_sequence, browserless=False)

        success = all(r.get("success", False) for r in results) if results else True
        return {
            "success": success,
            "steps": results,
        }

    async def _replay_steps(
        self,
        session_id: str,
        action_sequence: List[Dict[str, Any]],
        *,
        browserless: bool,
    ) -> List[Dict[str, Any]]:
        """Resolve + execute each replay step against the session registry."""
        session = self.kernel.sessions.get(session_id, {})
        registry = session.get("capability_registry")
        if not isinstance(registry, CapabilityRegistry):
            if session.get("_registry_seed_tools"):
                self._sync_session_capabilities(session_id)
            elif not browserless:
                # ``refresh_schemas`` reads the live page; only reachable on the
                # browser path. A structured mount always ships a registry.
                await self.refresh_schemas(session_id)
            registry = session.get("capability_registry")
        if not isinstance(registry, CapabilityRegistry):
            raise RuntimeError("Replay session has no executable capability registry")

        results: List[Dict[str, Any]] = []
        for step in action_sequence:
            tool_name = step.get("tool")
            args = step.get("args", {})
            entry = registry.get(str(tool_name or ""))
            if entry is None:
                step_result = {
                    "success": False,
                    "error": f"Capability {tool_name!r} is not registered for replay",
                }
            else:
                step_result = await self._execute_registry_entry(
                    session_id,
                    session,
                    entry,
                    args,
                )
            results.append(step_result)
            if not step_result.get("success", True):
                break
        return results

    @staticmethod
    def _replay_step_policy(
        step: Dict[str, Any], tool_meta: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        meta = dict(tool_meta or step.get("meta") or {})
        meta.setdefault("action", step.get("action") or step.get("tool"))
        effect = classify_tool_operation(meta)
        if effect is SideEffect.READ_ONLY:
            return {"allowed": True, "side_effect": effect.value}
        return {
            "allowed": False,
            "side_effect": effect.value,
            "error": {
                "code": "consequential_replay_rejected",
                "message": "Replay is limited to verified read-only actions.",
                "retryable": False,
                "requires_reconciliation": True,
            },
        }

    @staticmethod
    def _replay_failure_policy(
        trace: List[Dict[str, Any]],
        reconciliation: Optional[Dict[str, Any]],
    ) -> Dict[str, bool]:
        reconciled = bool(
            isinstance(reconciliation, dict) and reconciliation.get("verified") is True
        )
        requires_reconciliation = False
        for entry in trace:
            result = entry.get("result") if isinstance(entry, dict) else None
            error = result.get("error") if isinstance(result, dict) else None
            if isinstance(error, dict) and (
                error.get("requires_verification") is True
                or error.get("code") == "transmission_indeterminate"
            ):
                requires_reconciliation = True
                break
            meta = dict(entry.get("meta") or {}) if isinstance(entry, dict) else {}
            if isinstance(entry, dict):
                meta.setdefault("action", entry.get("action") or entry.get("tool"))
            if classify_tool_operation(meta) is not SideEffect.READ_ONLY:
                requires_reconciliation = True
                break
        return {
            "preserve_trace": True,
            "allow_live_fallback": not requires_reconciliation or reconciled,
            "requires_reconciliation": requires_reconciliation and not reconciled,
        }

    async def crawl(
        self,
        target: str,
        limit: int = 20,
        max_depth: int = 2,
        same_domain: bool = True,
        formats: Tuple[str, ...] = ("markdown",),
        # FIX 2a: 'max_pages' is a backward-compatible alias for 'limit'.
        # If both are given, max_pages takes precedence.
        max_pages: Optional[int] = None,
        # C-F5: Firecrawl-style frontier filters (glob patterns on the URL path).
        include_paths: Optional[List[str]] = None,
        exclude_paths: Optional[List[str]] = None,
        # C-F3: Parallel crawl — process each BFS depth level concurrently.
        # concurrency=1 reproduces the original serial behaviour exactly.
        concurrency: int = 5,
        authenticated: bool = False,
    ) -> List[Dict[str, Any]]:
        """BFS multi-page crawl seeded by *target*.

        Discovery order:
        1. Head 1 (Protocol Scout) parsed sitemap page URLs found in ``scout()``
           are enqueued before on-page links.
        2. On-page ``<a href>`` links collected during each page visit
           expand the frontier.

        Compliance: ``RobotsPolicy`` and ``RateLimiter`` from
        ``hydra_aci.compliance`` are applied to every URL before fetching.
        Both are instantiated fresh per crawl call so behaviour is
        consistent regardless of any global state.

        Parameters
        ----------
        target:
            Seed URL for the crawl.
        limit:
            Maximum number of pages to fetch (default 20).
        max_depth:
            Maximum link depth from the seed (default 2).
        same_domain:
            When *True* (default) only URLs sharing the seed's registered
            domain (netloc) are followed.
        formats:
            Output formats for each page dict — same keys as ``scrape()``.
        concurrency:
            Maximum number of pages to scrape concurrently within a depth
            level (default 5).  Use ``concurrency=1`` to reproduce the
            original serial behaviour.  (C-F3)
        authenticated:
            When ``True``, each page scrape reuses Head 6 authenticated
            structured execution and redacts signer-owned secret values.

        Returns
        -------
        list[dict]
            One dict per crawled page, in BFS order.  Each dict is the
            return value of ``scrape()`` plus a ``depth`` key.
        """
        from .compliance import RobotsPolicy, RateLimiter
        import fnmatch

        # FIX 2a: honour max_pages alias — takes precedence over limit when given.
        if max_pages is not None:
            limit = max_pages

        # Clamp concurrency to at least 1
        concurrency = max(1, concurrency)

        parsed_seed = urllib.parse.urlparse(target)
        seed_url = target if parsed_seed.scheme else f"https://{target}"
        seed_domain = urllib.parse.urlparse(seed_url).netloc
        # BUG #3 hardening: compare the registrable *host* (never the raw
        # netloc string), case-insensitively and tolerant of a trailing DNS
        # root dot -- e.g. "Example.com." and "example.com" (or an explicit
        # default port suffix a discovered link may or may not carry) must
        # still be recognized as the same crawl domain. This only matters
        # once discovered links carry the real hostname (Bug #2 fix) rather
        # than the DNS-pinned wire IP; before that fix every on-page link
        # resolved against the pinned IP and never matched here regardless.
        seed_host = (urllib.parse.urlparse(seed_url).hostname or "").rstrip(".").lower()

        robots = RobotsPolicy(respect=self.config.respect_robots)
        # FIX 2c: Read the real config field (rate_limit_rps); the non-existent
        # 'crawl_rate_per_sec' attribute was silently falling back to 1.0 via
        # getattr, ignoring any user-configured rate.
        limiter = RateLimiter(rate_per_sec=self.config.rate_limit_rps)

        visited: set = set()
        results: List[Dict[str, Any]] = []

        def _normalize(url: str) -> str:
            """Strip fragments and trailing slashes for dedup."""
            p = urllib.parse.urlparse(url)
            return urllib.parse.urlunparse(p._replace(fragment="")).rstrip("/")

        def _same_domain(url: str) -> bool:
            host = (urllib.parse.urlparse(url).hostname or "").rstrip(".").lower()
            return host == seed_host

        def _path_allowed(url: str) -> bool:
            """C-F5: include/exclude glob filters on the URL path (Firecrawl parity)."""
            path = urllib.parse.urlparse(url).path or "/"
            if include_paths and not any(fnmatch.fnmatch(path, pat) for pat in include_paths):
                return False
            if exclude_paths and any(fnmatch.fnmatch(path, pat) for pat in exclude_paths):
                return False
            return True

        def _is_eligible(url: str, depth: int) -> bool:
            """Return True when url+depth passes all filters."""
            norm = _normalize(url)
            if norm in visited:
                return False
            if same_domain and not _same_domain(url):
                return False
            if not _path_allowed(url):
                return False
            if depth > max_depth:
                return False
            return True

        # Build the initial frontier (current BFS level): list of (url, depth).
        # Sitemap URLs are seeded at depth 0, just like the seed itself.
        current_level: List[Tuple[str, int]] = []

        try:
            scout_results = await self.scout.scout(seed_url)
            sitemap_urls = scout_results.get("sitemap_urls", []) or []
            for page_url in sitemap_urls:
                if page_url:
                    norm = _normalize(page_url)
                    if norm not in visited and _is_eligible(page_url, 0):
                        current_level.append((page_url, 0))
        except Exception as exc:
            logger.warning("crawl: sitemap discovery failed for %s: %s", seed_url, exc)

        # Always start with the seed itself (prepend so it's processed first)
        seed_norm = _normalize(seed_url)
        if seed_norm not in {_normalize(u) for u, _ in current_level}:
            current_level.insert(0, (seed_url, 0))

        # C-F3: Process each BFS depth level concurrently with a bounded semaphore.
        # The semaphore caps simultaneous browser sessions; robots + rate-limit
        # compliance is enforced per-URL before scraping.
        sem = asyncio.Semaphore(concurrency)

        async def _process_url(url: str, depth: int) -> Tuple[Optional[Dict[str, Any]], List[str]]:
            """Fetch a single page; return (page_data_or_None, discovered_links)."""
            # Robots + rate-limit compliance
            if not await robots.allowed(url):
                logger.info("crawl: robots.txt disallows %s — skipping", url)
                return None, []
            await limiter.acquire(seed_domain)

            # FIX 2b: Always include 'links' when we need to grow the frontier.
            scrape_formats = formats
            if depth < max_depth and "links" not in formats:
                scrape_formats = tuple(formats) + ("links",)

            async with sem:
                try:
                    if authenticated:
                        page_data = await self.scrape(
                            url,
                            formats=scrape_formats,
                            authenticated=True,
                        )
                    else:
                        page_data = await self.scrape(url, formats=scrape_formats)
                except Exception as exc:
                    logger.warning("crawl: failed to scrape %s: %s", url, exc)
                    return None, []

            page_data["depth"] = depth
            discovered_links = page_data.get("links", [])
            # Strip the internally-added 'links' key when not explicitly requested.
            if "links" not in formats:
                page_data.pop("links", None)
            return page_data, discovered_links

        # BFS loop: process one depth level at a time.
        while current_level and len(results) < limit:
            # Deduplicate and apply limit before launching tasks.
            batch: List[Tuple[str, int]] = []
            for url, depth in current_level:
                if len(results) + len(batch) >= limit:
                    break
                norm = _normalize(url)
                if norm in visited:
                    continue
                if not _is_eligible(url, depth):
                    visited.add(norm)  # mark skipped as visited to avoid re-queuing
                    continue
                visited.add(norm)
                batch.append((url, depth))

            if not batch:
                break

            # Run all URLs in this batch concurrently (bounded by semaphore).
            tasks = [_process_url(url, depth) for url, depth in batch]
            batch_results = await asyncio.gather(*tasks, return_exceptions=False)

            # Collect results and build the next level's frontier.
            next_level: List[Tuple[str, int]] = []
            for (url, depth), (page_data, discovered_links) in zip(batch, batch_results):
                if page_data is not None:
                    results.append(page_data)
                if depth < max_depth and discovered_links:
                    for link in discovered_links:
                        ln = _normalize(link)
                        if ln not in visited:
                            next_level.append((link, depth + 1))

            current_level = next_level

        return results

    async def map(
        self,
        target: str,
        limit: int = 200,
        same_domain: bool = True,
    ) -> List[str]:
        """Fast URL inventory (Firecrawl ``/map`` equivalent).

        Prefers sitemap.xml URLs discovered by Head 1 (NO browser); falls back
        to a single-page ``<a href>`` link harvest (one browser session) when no
        sitemap is available. Returns a deduped list of URLs (capped at *limit*).
        """
        parsed = urllib.parse.urlparse(target)
        seed_domain = parsed.netloc or target
        seed_url = target if parsed.scheme else f"https://{target}"
        urls: List[str] = []
        seen: set = set()

        def _add(u: str) -> None:
            if not u or not u.startswith("http"):
                return
            norm = u.rstrip("/")
            if norm in seen:
                return
            if same_domain and urllib.parse.urlparse(u).netloc not in ("", seed_domain):
                return
            seen.add(norm)
            urls.append(u)

        # 1. Sitemap-derived URLs (no browser).
        try:
            scout_results = await self.scout.scout(seed_url)
            for u in scout_results.get("sitemap_urls", []) or []:
                _add(u)
                if len(urls) >= limit:
                    return urls[:limit]
        except Exception as exc:
            logger.warning("map: sitemap discovery failed for %s: %s", seed_url, exc)

        # 2. Fallback: single-page link harvest (one browser session).
        # Task 13: consistent robots/rate-limit compliance with crawl()
        # (item C) -- the sitemap-only path above never needs a live fetch
        # of *seed_url* itself, so it is deliberately exempt.
        if len(urls) < limit:
            from .compliance import RobotsPolicy, RateLimiter

            robots = RobotsPolicy(respect=self.config.respect_robots)
            limiter = RateLimiter(rate_per_sec=self.config.rate_limit_rps)
            try:
                if not await robots.allowed(seed_url):
                    logger.info("map: robots.txt disallows %s -- skipping link-harvest fallback", seed_url)
                    return urls[:limit]
                await limiter.acquire(seed_domain)
            except Exception as exc:
                logger.warning("map: compliance check failed for %s: %s", seed_url, exc)

            try:
                async with self._with_page(seed_url, "map") as (page, _sid):
                    links = await page.evaluate(
                        "() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)"
                    )
                for u in links or []:
                    _add(u)
                    if len(urls) >= limit:
                        break
            except Exception as exc:
                logger.warning("map: link harvest failed for %s: %s", seed_url, exc)

        return urls[:limit]

    async def extract(
        self,
        target: str,
        schema: Any,
        prompt: Optional[str] = None,
        authenticated: bool = False,
    ) -> Any:
        """Unified structured extraction dispatcher.

        Routing logic:
        - If *schema* is a ``pydantic.BaseModel`` subclass → delegates to
          ``export_to_pydantic(target, schema)``.
        - If *schema* is a ``dict`` (JSON Schema object) → uses
          ``agentql_query`` (semantic DOM extraction) when *prompt* is
          provided, otherwise falls back to ``dom_rag_query`` with the
          field names as the query string.

        Parameters
        ----------
        target:
            URL to extract from.
        schema:
            Either a Pydantic ``BaseModel`` subclass or a plain ``dict``
            representing a JSON Schema (``{"type": "object", "properties":
            {...}}``).
        prompt:
            Optional natural-language hint used when *schema* is a dict.
            Passed as the RAG query string.
        authenticated:
            When ``True``, any internal scrape used for structured extraction
            reuses Head 6 authenticated structured execution.

        Returns
        -------
        Any
            A populated Pydantic model instance when *schema* is a
            ``BaseModel`` subclass; a ``dict`` otherwise.
        """
        # Try Pydantic dispatch first
        try:
            from pydantic import BaseModel as _BaseModel
            if isinstance(schema, type) and issubclass(schema, _BaseModel):
                if authenticated:
                    return await self.export_to_pydantic(
                        target,
                        schema,
                        authenticated=True,
                    )
                return await self.export_to_pydantic(target, schema)
        except ImportError:
            pass

        # Dict / JSON-schema path
        if isinstance(schema, dict):
            properties = schema.get("properties", {})
            field_names = list(properties.keys())

            # Task 13: structured-first, no-LLM, no-browser fast path (cache/
            # discovered-api rungs only). Runs regardless of *prompt* -- a
            # prompt is a hint for the fallback heuristics below, not a
            # reason to skip a free structured win when the target already
            # is (or resolves to) a JSON API response. Skipped when
            # authenticated: the ladder's plain GET carries no H6
            # credentials/signing.
            if not authenticated:
                structured = await self._extract_via_fetch_ladder(target, schema)
                if structured is not None:
                    return structured

            # ROUTE BY CONTENT TYPE BEFORE CHOOSING A STRATEGY.
            # This fetch used to live INSIDE the `if _llm_available:` branch
            # below, so a run with no LLM key never learned what it was
            # pointed at and fell through to `agentql_query`/`dom_rag_query`
            # -- both of which navigate Chromium. Against a PDF that is a
            # guaranteed BrowserNavigationError (measured live on
            # census.gov/.../p60-280.pdf), because a browser cannot render a
            # binary document into a DOM at any point in the future.
            # Hoisted above the key gate so the keyless path gets documents
            # too; ONE ladder call, reused by whichever strategy runs next.
            # Authenticated stays out: the ladder's plain GET carries no H6
            # credentials/signing.
            document = None
            if not authenticated:
                document = await self._fetch_document_via_ladder(target, authenticated=authenticated)

            # C-F6: When an LLM is configured, scrape the page and use the LLM
            # to fill the schema fields from the prose content.  Gated on key
            # presence so NO-key behaviour is byte-identical to the original.
            try:
                from .llm_policy import async_call_llm, has_llm_key, _extract_json
                try:
                    _llm_available = has_llm_key(self.vault)
                except TypeError:
                    # Preserve compatibility with injected zero-argument test
                    # predicates while production uses the H6-aware signature.
                    _llm_available = has_llm_key()
            except ImportError:
                _llm_available = False

            if _llm_available:
                try:
                    # Task 13: feed the LLM real page content without paying
                    # for a browser when the fetch ladder's cache/static
                    # rungs can already serve it (server-rendered HTML).
                    # Falls back to the unchanged self.scrape() browser path
                    # for JS/SPA pages or when authenticated (H6 needs the
                    # real browser/signer flow).
                    prose = None
                    browser_launched = True
                    provenance = None
                    if document is not None:
                        prose = document.markdown or ""
                        browser_launched = False
                        provenance = document.provenance
                    if prose is None:
                        # Use the markdown rendering, not "prose": prose is a
                        # stripped visible-text pass that drops structured
                        # content (e.g. list/card items rendered as div/span,
                        # like JS-rendered quote/product cards), whereas
                        # markdown preserves the headings/lists/links the LLM
                        # needs to fill the schema. (Matches the ladder path
                        # above, which already feeds ``doc.markdown``.)
                        scrape_result = await self.scrape(
                            target,
                            formats=("markdown",),
                            authenticated=authenticated,
                        )
                        prose = (
                            scrape_result.get("markdown", "")
                            or scrape_result.get("prose", "")
                            or ""
                        )
                        browser_launched = bool(scrape_result.get("browser_launched", True))

                    schema_str = json.dumps(schema, indent=2)
                    # READ-15 SIBLING, AND THE WORST OF THEM. This cut is paired
                    # with "if a field cannot be found, use null", so a value
                    # sitting at character 8,000 of a long page came back as a
                    # confident `null` -- a FABRICATED ABSENCE, indistinguishable
                    # from a field the page really omits. Naming the cut is what
                    # lets the model say "not in the part I was shown" instead.
                    shown = prose[:6000]
                    cut_note = (
                        f"\n\n[TRUNCATED: this is the first {len(shown)} of "
                        f"{len(prose)} characters of the page. A field you cannot "
                        "find may simply lie past this cut.]"
                        if len(prose) > len(shown)
                        else ""
                    )
                    llm_prompt = (
                        f"Extract structured data from the following page content according to "
                        f"this JSON Schema:\n\n{schema_str}\n\n"
                        f"Page content:\n{shown}{cut_note}\n\n"
                        f"Return ONLY a valid JSON object with the schema's properties filled in "
                        f"from the page content. If a field cannot be found, use null."
                    )
                    raw_response = await async_call_llm(
                        llm_prompt,
                        vault=self.vault,
                    )
                    extracted = _extract_json(raw_response)
                    if extracted is not None:
                        # Task 13: validate the LLM's output against *schema*
                        # and retry once (with the validation errors fed
                        # back) on mismatch; an unresolved mismatch after the
                        # retry is an honest partial (the original
                        # best-effort `extracted`), never a fabricated pass.
                        from .data.extract_validate import (
                            validate_against_schema, coerce_to_schema, should_retry,
                        )
                        ok, errors = validate_against_schema(extracted, schema)
                        if not ok and should_retry(errors):
                            coerced = coerce_to_schema(extracted, schema)
                            ok_coerced, _ = validate_against_schema(coerced, schema)
                            if ok_coerced:
                                extracted = coerced
                            else:
                                retry_prompt = (
                                    llm_prompt
                                    + f"\n\nYour previous answer failed schema validation with "
                                    f"these problems: {errors}. Return corrected JSON only."
                                )
                                raw_retry = await async_call_llm(
                                    retry_prompt,
                                    vault=self.vault,
                                )
                                retried = _extract_json(raw_retry)
                                if retried is not None:
                                    ok_retried, _ = validate_against_schema(retried, schema)
                                    if ok_retried:
                                        extracted = retried
                                    # else: honest partial -- keep the original best-effort `extracted`.
                        if not authenticated:
                            output: Dict[str, Any] = (
                                dict(extracted) if isinstance(extracted, dict) else {"result": extracted}
                            )
                            # Same contract the no-LLM text route has always had:
                            # a field this route could not fill is NAMED, not
                            # quietly omitted. Without it a caller cannot tell
                            # "the page does not say" from "we did not look".
                            if isinstance(extracted, dict):
                                self._note_unfilled_fields(output, field_names)
                            output["browser_launched"] = browser_launched
                            if provenance is not None:
                                from .data.provenance import attach_provenance
                                attach_provenance(output, provenance)
                            return output
                        return extracted
                    logger.warning("extract: LLM response could not be parsed as JSON; falling back to heuristic")
                except Exception as exc:
                    logger.warning("extract: LLM extraction failed (%s); falling back to heuristic", exc)

            # THE DOCUMENT ROUTE. Everything below this point navigates a
            # browser, and a browser cannot open a PDF/DOCX/XLSX. When the
            # ladder already handed us a parsed document, extract from its
            # text instead of driving Chromium at bytes it cannot render.
            # Deliberately scoped to documents (`document_backend`), NOT to
            # "the ladder answered": an ordinary HTML page keeps its existing
            # browser strategy, so this is content-type routing and not a
            # silent replacement of the extraction path for the whole web.
            if document is not None and self._is_document_result(document):
                text = document.markdown or ""
                if not field_names:
                    doc_out: Dict[str, Any] = {"result": text}
                else:
                    doc_out = self._fields_from_text(text, field_names)
                doc_out["browser_launched"] = False
                if document.provenance is not None:
                    from .data.provenance import attach_provenance

                    attach_provenance(doc_out, document.provenance)
                return doc_out

            if prompt:
                # Use agentql semantic extraction with field names as queries
                return await self.agentql_query(target, field_names or [prompt])

            # No prompt: use dom_rag_query with joined field names as query
            query = prompt or " ".join(field_names) or "extract all fields"
            chunks = await self.dom_rag_query(target, query)
            if not field_names:
                return {"result": "\n".join(chunks)}
            # ONE VALUE PER FIELD, OR NONE -- NEVER THE SAME BLOB TWICE.
            # This was `{field: chunks[i % len(chunks)] ...}`. Without a vector model
            # `chunks` has length ONE, so `i % 1` is 0 for every i and EVERY requested
            # field received the identical first-4000-character blob, presented as that
            # field's extracted value. A caller asking for `ceo` and `revenue` got the
            # same paragraph under both names with nothing signalling a problem -- the
            # worst failure available when no human is watching.
            #
            # `_fields_from_text` is the single owner of the replacement rule, shared
            # with the document route above so it cannot drift between the two.
            return self._fields_from_text("\n".join(chunks), field_names)

        raise TypeError(
            f"schema must be a pydantic BaseModel subclass or a dict JSON Schema, "
            f"got {type(schema)!r}"
        )

    async def run(
        self,
        goal: str,
        target: Optional[str] = None,
        max_steps: int = 10,
        policy: Optional[PolicyCallable] = None,
        wall_budget_seconds: Optional[float] = None,
        attachments: Optional[Sequence[str | Path]] = None,
        download_dir: Optional[str | Path] = None,
    ) -> Dict[str, Any]:
        """``wall_budget_seconds`` bounds the agent loop's own wall clock and returns
        PARTIAL progress with a typed terminal when it is reached.

        Prefer it over wrapping this call in ``asyncio.wait_for``: an external
        cancellation discards everything the run achieved, which is why the live
        board reported ``steps=0, browser_launched=None`` for every timeout and why
        the heavy tail was misread as contention. Opt-in; ``None`` keeps the run
        unbounded exactly as before.
        """
        # O4: a caller who never called start() still gets the registry half of
        # MCP discovery. Scheduling is O(1) and nothing is awaited here, so this
        # adds no latency to the run -- the sweep lands concurrently and
        # ``mcp_registry_ready()`` is what waits for it, bounded.
        self._schedule_mcp_registry_discovery()
        # Forward the budget ONLY when the caller set one, so the legacy delegation
        # stays byte-identical (tests/runtime/test_surface_equivalence.py asserts
        # this surface delegates without reshaping -- an always-present kwarg is
        # reshaping, even when its value is None).
        extra: Dict[str, Any] = {}
        if wall_budget_seconds is not None:
            extra["wall_budget_seconds"] = wall_budget_seconds
        if attachments is not None or download_dir is not None:
            from .runtime.run_contract import RunRequest

            extra["request"] = RunRequest(
                goal=goal,
                target=target,
                max_steps=max_steps,
                attachments=tuple(str(path) for path in (attachments or ())),
                download_dir=str(download_dir) if download_dir is not None else None,
            )
        # OPS-38: every backend already reports its REAL prompt/completion
        # tokens into `llm_policy`, and nothing in the shipped package read
        # them -- so "what did this run cost?" had a true answer that never
        # left the module. Measured as a delta around the run (never a reset,
        # so a benchmark harness's own accounting is untouched) and disclosed
        # as unattributable when a concurrent run makes the process-global
        # counter ambiguous. A run reporting `total_tokens: 0` did not think,
        # whatever else it claims -- the driverless degradation announces
        # itself here.
        from . import llm_policy as _llm_policy

        with _llm_policy.usage_window() as token_usage:
            # THE AGENT LOOP NEVER ASKED WHETHER IT HAD BEEN HERE BEFORE.
            # `_try_replay_fast_path` was consulted only by `execute()`
            # (:987); an instrumented full `run()` against a real URL recorded
            # REPLAY_FASTPATH_CALLS = 0. So the ~49% saving measured in
            # `a23b72c` reached the single-capability surface only, while the
            # agent loop -- where ~85% of wall time is driver round-trips --
            # re-derived everything on every repeat visit.
            #
            # Consult before delegating, fall straight through on any miss, so
            # a caller who never hits replay sees byte-identical behaviour.
            # Reuses `_try_replay_fast_path` verbatim: its stored-column
            # gating, its honest replayed/cache_hit labels, its derived-AND-
            # guarded answer, and -- what makes this safe to extend beyond
            # `execute()` -- its per-step policy gate, VERIFIED by execution:
            # a `click` step returns allowed=False/consequential_replay_
            # rejected and aborts the replay before any session opens, so a
            # stored mutation can never be re-run.
            #
            # THREE THINGS THE AGENT SURFACE ADDS THAT `execute()` LACKS, all
            # refused rather than guessed at: a file transfer is not a pure
            # read; a caller-supplied policy means the caller wanted control;
            # and with no target there is no domain to key the plan on, so
            # guessing one would serve another site's plan.
            # ORDER MATTERS HERE, and getting it wrong turned the gate RED.
            # Reading `self.config` FIRST meant a targetless run touched it
            # before the cheap `target` check could short-circuit -- and
            # `test_a_run_reports_what_it_spent.py` drives
            # `HydraSDK.__new__(HydraSDK)`, a bare instance with no `config`
            # at all, through `run()` with no target. So: the free checks
            # first, then attribute access, and an SDK with no archive has
            # nothing to consult and correctly falls through.
            replayed_result = None
            if (
                target
                and policy is None
                and attachments is None
                and download_dir is None
                and getattr(self, "archive", None) is not None
                and bool(
                    getattr(getattr(self, "config", None), "enable_replay", True)
                )
            ):
                replayed_result = await self._try_replay_fast_path(
                    target,
                    goal,
                    freshness_checker=getattr(self, "freshness_checker", None),
                )
            if replayed_result is not None:
                result = replayed_result
            else:
                result = await self.orchestrator.run(
                    goal,
                    target,
                    max_steps=max_steps,
                    policy=policy,
                    **extra,
                )
        if isinstance(result, dict):
            result["token_usage"] = dict(token_usage)
            # LAST LINE: no page dump leaves the public boundary, whatever path
            # produced it. `_guard_run_answer` is already applied at four
            # INTERIOR exits, which is structurally not enough -- every exit
            # added later starts unguarded, and its own docstring records that
            # happening ("SIX returns, not the three I guarded by reading the
            # code"). Measured on board 19's C2: 800 characters of Hacker News
            # nav markdown, carrying no story title, returned at one step under
            # `stop_reason=verified_success`; fed that exact string the guard
            # blanks it correctly, so the path had bypassed it.
            #
            # Reusing the existing owner, never a second implementation. Runs
            # BEFORE journaling so the journal records the corrected result
            # rather than the dump.
            from .runtime.orchestrator import _guard_run_answer

            _guard_run_answer(result, goal)
        self._journal_run_result(result, goal=goal, target=target, max_steps=max_steps)
        return result

    def _get_run_store(self) -> Optional[RunStore]:
        if self._run_store_initialized:
            return self._run_store
        self._run_store_initialized = True
        try:
            self._run_store = get_default_run_store()
        except Exception as exc:  # noqa: BLE001 - persistence must never abort a run
            self._run_store_init_error = exc.__class__.__name__
            logger.warning("SDK: durable run journal unavailable (%s).", exc.__class__.__name__)
        return self._run_store

    def _journal_run_result(
        self,
        result: Dict[str, Any],
        *,
        goal: Optional[str],
        target: Optional[str],
        max_steps: Optional[int] = None,
        fallback_run_id: Optional[str] = None,
    ) -> None:
        """Persist one redaction-safe lifecycle snapshot without affecting execution."""
        if not isinstance(result, dict):
            return
        store = self._get_run_store()
        if store is None:
            result["persistence_warning"] = {
                "status": "unavailable",
                "reason": self._run_store_init_error or "RunStoreUnavailable",
            }
            return
        run_id = str(result.get("run_id") or result.get("session_id") or fallback_run_id or "")
        if not run_id:
            return
        try:
            existing = store.get_run(run_id)
            if existing is None:
                store.record_run_started(
                    run_id=run_id,
                    workspace_id=None,
                    tenant_id=self._archive_tenant(),
                    goal=goal,
                    target=target,
                    deadline_at=None,
                )
            run_status = str(result.get("run_status") or result.get("status") or "unknown")
            store.record_run_update(
                run_id=run_id,
                status=run_status,
                route_summary=(
                    result.get("route_summary")
                    if isinstance(result.get("route_summary"), dict)
                    else result.get("route_plan")
                    if isinstance(result.get("route_plan"), dict)
                    else None
                ),
                telemetry={
                    "steps": result.get("steps"),
                    "browser_launched": result.get("browser_launched"),
                },
                budgets_snapshot={
                    "max_steps": max_steps,
                    "steps_used": result.get("steps"),
                },
            )
            resume_token = result.get("resume_token") or result.get("resume_id")
            if bool(result.get("recoverable")) and isinstance(resume_token, str):
                session = self.kernel.sessions.get(run_id) or {}
                pending_record = session.get("_pending_human") or {}
                store.record_pending(
                    run_id=run_id,
                    resume_token=resume_token,
                    kind=str(result.get("kind") or run_status),
                    tool_meta=(
                        pending_record.get("tool_meta")
                        if isinstance(pending_record.get("tool_meta"), dict)
                        else None
                    ),
                    arguments=(
                        pending_record.get("arguments")
                        if isinstance(pending_record.get("arguments"), dict)
                        else None
                    ),
                    expires_at=None,
                )
            else:
                store.record_terminal(
                    run_id=run_id,
                    status=run_status,
                    answer_redacted=(
                        result.get("answer") if isinstance(result.get("answer"), str) else None
                    ),
                    error=result.get("error") if isinstance(result.get("error"), dict) else None,
                )
                if run_id not in self.kernel.sessions:
                    store.record_cleanup(run_id=run_id, closed=True, orphaned=False)
        except Exception as exc:  # noqa: BLE001 - a journal is never on the execution path
            logger.warning("SDK: durable run journal write failed (%s).", exc.__class__.__name__)
            result["persistence_warning"] = {
                "status": "unavailable",
                "reason": exc.__class__.__name__,
            }

    def durable_run_status(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Return a deliberately small, redaction-safe durable status projection."""
        store = self._get_run_store()
        if store is None:
            return None
        try:
            record = store.get_run(run_id)
        except Exception:
            return None
        if record is None:
            return None
        return {
            "run_id": record.run_id,
            "status": record.status,
            "resumable": record.resumable,
            "pending_kind": record.pending_kind,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "deadline_at": record.deadline_at,
            "closed": record.closed,
            "orphaned": record.orphaned,
            "failure_class": record.failure_class,
        }


    async def diff(
        self,
        target: str,
        cdp_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """C-F7: Content change-tracking (Firecrawl change-tracking parity).

        Scrapes *target*, computes a sha256 of its prose content, compares it
        with the newest body archived for THIS URL through the same renderer,
        and returns a unified diff. The check is then archived, so the *next*
        call diffs against this one -- and so "what did it say in March" stays
        answerable long after the snapshot cache would have expired it.

        Parameters
        ----------
        target:
            URL to check for changes.
        cdp_url:
            Optional CDP endpoint for the browser session.

        Returns
        -------
        dict
            ``{"changed": bool, "diff": str, "url": str,
               "old_hash": str|None, "new_hash": str}``

        The ``diff`` key contains a unified-diff string (empty when
        ``changed`` is False).  The stored snapshot is updated atomically
        so concurrent callers get correct deltas.
        """
        import urllib.parse as _urlparse

        parsed = _urlparse.urlparse(target)
        domain = parsed.netloc or target

        # THE BASELINE IS THE PERMANENT ARCHIVE, NOT THE SNAPSHOT CACHE.
        #
        # This read used to be `get_content_snapshot(domain)` -- a row keyed by
        # DOMAIN, written INSERT OR REPLACE, and deleted on the profile TTL.
        # Two consequences, both of which made "has this changed since I last
        # checked" answer wrongly:
        #
        #   - Watching /pricing right after /careers reported the difference
        #     BETWEEN THE TWO PAGES as a change to /pricing (reproduced live by
        #     the capability census). A `_same_page` guard patched that by
        #     THROWING THE BASELINE AWAY; keyed by url, the collision cannot
        #     happen in the first place.
        #   - After the TTL swept the row, a page watched for a year answered
        #     "first capture" again, with no history to say otherwise.
        #
        # The renderer is part of the baseline's identity. A body captured
        # through Head 2's prose renderer and one captured through the ladder
        # differ in ways THE PAGE did not, so a baseline taken through another
        # renderer is not evidence about this page and is not used. Reporting
        # "first capture" is the honest answer there; reporting a redesign
        # would be a confident wrong one.
        #
        # READ THE PREVIOUS CHECK BEFORE TAKING THE CURRENT ONE -- ordering
        # that was paid for once already: `scrape()` persists a snapshot of
        # every static fetch, so reading afterwards read back THIS call's own
        # fetch. MEASURED live on quotes.toscrape.com, a page that does not
        # change: two consecutive calls both answered changed=True with
        # identical old and new hashes, i.e. a page diffed against itself,
        # forever.
        tenant = self._archive_tenant()
        history = self.archive.list_content_versions(target, tenant=tenant)

        # Scrape current prose
        scrape_result = await self.scrape(target, formats=("prose",), cdp_url=cdp_url)
        new_text = scrape_result.get("prose", "") or ""
        new_hash = hashlib.sha256(new_text.encode("utf-8", errors="replace")).hexdigest()
        render = self._render_key_of(scrape_result)

        previous = next((v for v in history if v["render"] == render), None)
        old_text = previous["content_text"] if previous else None
        old_hash = previous["content_hash"] if previous else None

        changed = old_hash != new_hash

        # One owner for "what changed between two bodies" (Head 8's
        # `describe_change`), so the watcher, the changelog and a two-URL
        # comparison cannot report three different numbers for one question.
        change = describe_change(
            old_text or "", new_text,
            label=target,
            old_label=f"{target} (stored)",
            new_label=f"{target} (current)",
        )
        if changed and old_text is not None:
            diff_str = change["diff"]
        elif changed and old_text is None:
            # First time — no previous snapshot to diff against
            diff_str = "(no previous snapshot -- this is the first capture)"
        else:
            diff_str = ""

        # Keep the snapshot CACHE warm (always). This is no longer the
        # baseline -- that is the permanent archive above -- but the fetch
        # ladder's cache rung and its freshness gate read this row, and diff()
        # has just paid for a live body, so leaving it stale would slow every
        # later fetch of the page for nothing.
        # Use save_profile's content_text param; we only need to persist the
        # snapshot, not a full structural profile. Get or create a minimal profile.
        existing_profile = self.archive.get_profile(domain)
        if existing_profile:
            self.archive.save_profile(
                domain=domain,
                fingerprint_hash=existing_profile.get("fingerprint_hash", ""),
                axtree=existing_profile.get("axtree") or {},
                jit_tools=existing_profile.get("jit_tools") or [],
                discovered_apis=existing_profile.get("discovered_apis") or [],
                content_text=new_text,
                capabilities=existing_profile.get("capabilities"),
                route_plan=existing_profile.get("route_plan"),
                probe_memory=existing_profile.get("probe_memory"),
                content_url=target,
            )
        else:
            # No structural profile yet — persist a minimal one just for the snapshot.
            self.archive.save_profile(
                domain=domain,
                fingerprint_hash="",
                axtree={},
                jit_tools=[],
                discovered_apis=[],
                content_text=new_text,
                content_url=target,
            )

        # Every check is also archived permanently (WATCH-16), so "what did it
        # say in March" stays answerable after the snapshot cache's TTL has
        # long since thrown this body away.
        archived = self._archive_content_version(target, new_text, render=render)

        return {
            "url": target,
            "changed": changed,
            "diff": diff_str,
            "old_hash": old_hash,
            "new_hash": new_hash,
            # WATCH-28b + the cache-buster guard: a ratio and a label, with the
            # threshold that produced the label, and `volatile_only` for a
            # change that is only a timestamp moving.
            "semantic_changed": change["semantic_changed"] if old_text is not None else changed,
            "volatile_only": change["volatile_only"] if old_text is not None else False,
            "change_ratio": change["change_ratio"] if old_text is not None else 0.0,
            "change_class": change["change_class"] if old_text is not None else "first_capture",
            "change_ratio_threshold": change["change_ratio_threshold"],
            "changed_lines": change["changed_lines"] if old_text is not None else 0,
            "total_lines": change["total_lines"],
            "archived": archived,
        }

    # ── C-ARCHIVE: permanent archive, changelog, recall, compare, watch ─────

    def _render_key_of(self, result: Optional[Dict[str, Any]]) -> str:
        """Which renderer produced this body.

        Two captures of one URL taken through different renderers (browser
        prose vs the static rung vs the reader proxy) differ in ways the PAGE
        did not. Recording the renderer is what lets the changelog say "not
        comparable" instead of reporting a redesign every time the ladder
        picks another rung.
        """
        if not isinstance(result, dict):
            return "unknown"
        if result.get("browser_launched"):
            return "browser:prose"
        method = ((result.get("provenance") or {}) if isinstance(result.get("provenance"), dict) else {}).get("method")
        return f"ladder:{method or 'unknown'}"

    def _archive_content_version(
        self, url: str, text: Optional[str], *, render: str = "unknown", pinned: bool = False,
    ) -> Dict[str, Any]:
        """Append one observation to the permanent archive. Never raises.

        An EMPTY body is never archived: a failed fetch stored as a version
        would read, forever after, as the day the page went blank -- and every
        later diff would report a fabricated redesign against it.

        Secret-looking content is never archived either. This is the same
        guard `_cache_scrape_snapshot` applies, and the archive cannot be the
        more permissive of the two: it keeps what the cache expires. The
        refusal is REPORTED (`reason`), never silent -- a caller who thinks a
        page is archived and finds nothing later has been misled twice.
        """
        if not (text or "").strip():
            return {"recorded": False, "reason": "empty_capture"}
        try:
            if self.archive._memory_payload_has_secret(text):
                logger.debug("archive: refusing to archive secret-looking content from %s", url)
                return {"recorded": False, "reason": "secret_looking_content"}
        except Exception as exc:  # noqa: BLE001 - a guard that raises must not archive
            return {"recorded": False, "reason": f"secret_guard_failed: {type(exc).__name__}: {exc}"}
        try:
            return self.archive.record_content_version(
                url, text, tenant=self._archive_tenant(), render=render, pinned=pinned,
            )
        except Exception as exc:  # noqa: BLE001 - archiving is never the caller's failure
            logger.debug("archive: could not record a version of %s: %s", url, exc)
            return {"recorded": False, "reason": f"{type(exc).__name__}: {exc}"}

    async def _capture_page_text(
        self, target: str, *, cdp_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """One fetch of *target*'s readable text, for archiving/comparison.

        Ladder first (browserless, seconds), browser prose last -- MEASURED at
        3.1s vs 30.8s on the same page, which is the difference between
        watching a list of twenty URLs and not being able to.

        The cache rung is SKIPPED: our own stored body is exactly what it
        would serve, so a watcher asking "did this change?" would be answered
        with the answer it stored last time, forever.

        Returns ``{"url", "text", "render", "ok", "error"}`` and never raises:
        a fetch that failed must be reported as a failed fetch, never
        archived as an empty page.
        """
        full_url = target if urllib.parse.urlparse(target).scheme else f"https://{target}"
        try:
            ladder = self._get_fetch_ladder()
            result = await ladder.fetch_document(full_url, sdk=self, skip_cache=True)
        except Exception as exc:  # noqa: BLE001 - fall through to the browser
            logger.debug("archive: ladder capture failed for %s: %s", full_url, exc)
            result = None
        if result is not None and (result.markdown or "").strip():
            method = getattr(result.provenance, "method", None) if result.provenance else None
            return {
                "url": full_url, "text": result.markdown,
                "render": f"ladder:{method or 'unknown'}", "ok": True, "error": None,
            }
        try:
            scraped = await self.scrape(full_url, formats=("prose",), cdp_url=cdp_url)
        except Exception as exc:  # noqa: BLE001 - reported, never raised at the caller
            return {"url": full_url, "text": "", "render": "none", "ok": False,
                    "error": f"{type(exc).__name__}: {exc}"}
        text = scraped.get("prose") or ""
        return {
            "url": full_url, "text": text, "render": self._render_key_of(scraped),
            "ok": bool(text.strip()),
            "error": None if text.strip() else "empty_body",
        }

    async def archive_page(
        self, target: str, *, pinned: bool = False, cdp_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """WATCH-16: capture *target* into the permanent local archive.

        Unlike the content-snapshot cache (one row per domain, replaced on
        every write, deleted on the profile TTL), an archived version is kept:
        capping is by explicit version/byte caps, oldest first, and whatever
        the caps took is reported as ``versions_truncated``.
        """
        capture = await self._capture_page_text(target, cdp_url=cdp_url)
        if not capture["ok"]:
            return {
                "url": capture["url"], "archived": False,
                "error": capture["error"] or "capture_failed",
                **self.archive.content_history(capture["url"], tenant=self._archive_tenant()),
            }
        recorded = self._archive_content_version(
            capture["url"], capture["text"], render=capture["render"], pinned=pinned,
        )
        history = self.archive.content_history(capture["url"], tenant=self._archive_tenant())
        return {
            "url": capture["url"],
            "archived": bool(recorded.get("recorded")),
            "content_hash": recorded.get("content_hash"),
            "captured_at": recorded.get("captured_at"),
            "changed": recorded.get("changed"),
            "semantic_changed": recorded.get("semantic_changed"),
            "render": capture["render"],
            "chars": len(capture["text"]),
            **history,
        }

    def pin_version(
        self,
        target: str,
        content_hash: Optional[str] = None,
        *,
        pinned: bool = True,
    ) -> Dict[str, Any]:
        """Exempt an archived version of *target* from eviction, or release it.

        Without *content_hash* this acts on the newest archived version. This
        is the other half of the pin budget: the cap's refusal says "unpin
        something before pinning more", and a refusal whose remedy has no
        route is a dead end, not an error message.
        """
        tenant = self._archive_tenant()
        digest = content_hash
        if not digest:
            newest = self.archive.list_content_versions(
                target, tenant=tenant, limit=1, include_text=False,
            )
            if not newest:
                return {"url": target, "pinned": False, "changed": False,
                        "error": "this url has never been archived"}
            digest = newest[0]["content_hash"]
        try:
            changed = self.archive.pin_content_version(
                target, digest, tenant=tenant, pinned=pinned,
            )
        except ValueError as exc:
            return {"url": target, "content_hash": digest, "pinned": False,
                    "changed": False, "error": str(exc)}
        history = self.archive.content_history(target, tenant=tenant)
        # History spread FIRST: it carries its own `pinned` (a COUNT), and
        # letting that overwrite this call's `pinned` (a state) made the
        # result say `pinned: 1` where the caller reads a boolean.
        return {
            **history,
            "url": target,
            "content_hash": digest,
            "pinned": pinned,
            "pinned_versions": history["pinned"],
            "changed": changed,
        }

    def changelog(self, target: str, *, limit: Optional[int] = None) -> Dict[str, Any]:
        """WATCH-13: every recorded change to *target*, oldest first."""
        tenant = self._archive_tenant()
        history = self.archive.content_history(target, tenant=tenant)
        return {
            **history,
            "changes": self.archive.content_changelog(target, tenant=tenant, limit=limit),
        }

    def recall(self, target: str, at: Any) -> Dict[str, Any]:
        """WATCH-42: what *target* said at a past moment -- or an honest miss.

        ``found`` is False when the archive holds nothing captured at or
        before *at*; the current body is NOT substituted, because "here is
        what it says now" is not an answer to "what did it say then".
        """
        tenant = self._archive_tenant()
        version = self.archive.content_version_at(target, at, tenant=tenant)
        history = self.archive.content_history(target, tenant=tenant)
        if version is None:
            return {
                "url": history["url"], "asked_for": at, "found": False,
                "content_text": None,
                "reason": (
                    "nothing archived at or before that moment"
                    if history["versions"]
                    else "this url has never been archived"
                ),
                **history,
            }
        return {
            "url": history["url"], "asked_for": at, "found": True,
            "captured_at": version["captured_at"],
            "last_seen_at": version["last_seen_at"],
            "content_hash": version["content_hash"],
            "content_text": version["content_text"],
            "render": version["render"],
            **{k: v for k, v in history.items() if k != "url"},
        }

    async def compare_pages(
        self, left: str, right: str, *, cdp_url: Optional[str] = None, archive: bool = True,
    ) -> Dict[str, Any]:
        """WATCH-12: diff two URLs against each other, directly.

        No stored baseline is involved: both sides are fetched now. When the
        two bodies came through different renderers the result is reported
        ``comparable=False`` -- the diff would then be between two renderings,
        and calling that a difference between two pages is the kind of
        confident wrong answer this capability exists to avoid.
        """
        left_capture, right_capture = await asyncio.gather(
            self._capture_page_text(left, cdp_url=cdp_url),
            self._capture_page_text(right, cdp_url=cdp_url),
        )
        failures = {
            capture["url"]: capture["error"]
            for capture in (left_capture, right_capture) if not capture["ok"]
        }
        if failures:
            return {
                "left": left_capture["url"], "right": right_capture["url"],
                "compared": False, "errors": failures,
            }
        if archive:
            for capture in (left_capture, right_capture):
                self._archive_content_version(
                    capture["url"], capture["text"], render=capture["render"],
                )
        change = describe_change(
            left_capture["text"], right_capture["text"],
            label=f"{left_capture['url']} vs {right_capture['url']}",
            old_label=left_capture["url"],
            new_label=right_capture["url"],
            comparable=left_capture["render"] == right_capture["render"],
        )
        return {
            "left": left_capture["url"], "right": right_capture["url"],
            "compared": True,
            "left_render": left_capture["render"], "right_render": right_capture["render"],
            "identical": not change["changed"],
            **change,
        }

    async def watch_pages(
        self,
        targets: Sequence[str],
        *,
        max_urls: int = 20,
        concurrency: int = 4,
        cdp_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """WATCH-15: check a LIST of pages for changes in one request.

        A bounded loop over the same capture every other archive verb uses --
        at most *max_urls* pages, at most *concurrency* in flight (several
        agents share one box; an unbounded fan-out here is what starved the
        browser in a recorded failure). Anything beyond the bound is reported
        as ``truncated``, never silently dropped.
        """
        requested = [str(t) for t in targets if str(t).strip()]
        watched = requested[:max_urls]
        semaphore = asyncio.Semaphore(max(1, int(concurrency)))

        async def _one(url: str) -> Dict[str, Any]:
            async with semaphore:
                capture = await self._capture_page_text(url, cdp_url=cdp_url)
                if not capture["ok"]:
                    return {"url": capture["url"], "ok": False,
                            "error": capture["error"] or "capture_failed"}
                previous = self.archive.list_content_versions(
                    capture["url"], tenant=self._archive_tenant(), limit=1,
                )
                recorded = self._archive_content_version(
                    capture["url"], capture["text"], render=capture["render"],
                )
                entry: Dict[str, Any] = {
                    "url": capture["url"], "ok": True,
                    "first_capture": bool(recorded.get("first_capture")),
                    "changed": bool(recorded.get("changed")),
                    "semantic_changed": bool(recorded.get("semantic_changed")),
                    "content_hash": recorded.get("content_hash"),
                    "render": capture["render"],
                }
                if previous:
                    change = describe_change(
                        previous[0]["content_text"], capture["text"],
                        label=capture["url"],
                        comparable=previous[0]["render"] == capture["render"],
                    )
                    entry.update({
                        "change_ratio": change["change_ratio"],
                        "change_class": change["change_class"],
                        "volatile_only": change["volatile_only"],
                        "comparable": change["comparable"],
                        "diff": change["diff"],
                    })
                return entry

        # ONE BAD URL MUST NOT DESTROY THE WHOLE BATCH. Without
        # `return_exceptions` a single raise inside `_one` propagates out of the
        # gather and kills the entire call, losing every page that already
        # succeeded -- while this method's own return shape carries a `failed`
        # list, i.e. per-URL failure is exactly what it promises, and its
        # docstring says results are "never silently dropped".
        #
        # `_capture_page_text` is documented as never raising and its failure is
        # already handled above (`ok: False`). The exposed calls are
        # `archive.list_content_versions` and `describe_change`, both unguarded:
        # a corrupt stored row in the 7th of 20 pages took the other 19 with it.
        # This is public capability -- CLI and MCP `hydra_watch_pages` -- so the
        # caller is another agent, which cannot re-run 19 captures to recover one
        # bad row.
        #
        # Handled at the gather rather than inside `_one` so ANY raise is caught,
        # including from code added later. `zip` is safe because gather preserves
        # input order, so each result keeps its own URL.
        raw_results = await asyncio.gather(
            *(_one(url) for url in watched), return_exceptions=True
        )
        results = [
            result
            if isinstance(result, dict)
            else {
                "url": url,
                "ok": False,
                "error": f"watch failed: {type(result).__name__}: {result}",
            }
            for url, result in zip(watched, raw_results)
        ]
        return {
            "watched": len(results),
            "requested": len(requested),
            "truncated": requested[max_urls:],
            "max_urls": max_urls,
            "changed": [r["url"] for r in results if r.get("semantic_changed")],
            "failed": [r["url"] for r in results if not r.get("ok")],
            "results": list(results),
        }

    async def _wayback_via_capture_url(
        self, target: str, timestamp: str,
    ) -> Optional[Dict[str, Any]]:
        """Resolve a capture by fetching Wayback's own dated URL.

        Returns ``None`` (never raises) when the fetch does not produce a
        body, so the caller falls back to the availability API. The REAL
        capture timestamp is read out of the redirect target rather than
        echoed back from the request: asking for 20200101 and being served
        the 2019-12-31 capture is normal, and reporting the requested date as
        though it were the captured date would misdate the evidence.
        """
        capture_url = (
            f"http://web.archive.org/web/{urllib.parse.quote(str(timestamp), safe='')}"
            f"id_/{target}"
        )
        try:
            ladder = self._get_fetch_ladder()
            result = await ladder.fetch_document(capture_url, sdk=self, skip_cache=True)
        except Exception as exc:  # noqa: BLE001 - fall back to the JSON API
            logger.debug("wayback: direct capture fetch failed for %s: %s", capture_url, exc)
            return None
        if result is None or not (result.markdown or "").strip():
            return None
        served = getattr(result.provenance, "source_url", None) if result.provenance else None
        match = re.search(r"/web/(\d{4,14})(?:[a-z]{2}_)?/", str(served or capture_url))
        return {
            "url": target,
            "timestamp": timestamp,
            "available": True,
            "snapshot_url": str(served or capture_url),
            "snapshot_timestamp": match.group(1) if match else None,
            "status": getattr(result.provenance, "status", None) if result.provenance else None,
            "resolved_by": "capture_url",
            "attempts": 1,
        }

    async def wayback_snapshot(self, target: str, timestamp: str) -> Dict[str, Any]:
        """WATCH-17 (half 1): resolve *target* at *timestamp* in the Wayback Machine.

        Reads through the ordinary ladder -- no new client, no new subsystem.
        *timestamp* is Wayback's own ``YYYYMMDDhhmmss`` (a prefix is fine:
        ``"20200101"``). ``available`` is False when the archive really holds
        no capture near that date, which is an answer, not a failure.

        RESOLUTION ORDER, and it was MEASURED, not assumed:

        - ``/web/<timestamp>id_/<url>`` first. It redirects to the nearest
          capture, so its final URL names the REAL capture time
          (``20191231233039`` for a 20200101 request), and it proves the
          capture exists by serving its bytes. ``id_`` asks for the archived
          body without Wayback's own banner, so a diff compares the pages
          rather than the archive's chrome.
        - the ``/wayback/available`` JSON API second, as a fallback. It
          returned ``"archived_snapshots": {}`` with HTTP 200 on 6 of 6
          requests for ``https://www.python.org/`` at 20200101 -- a date for
          which the direct URL resolved a capture immediately. Trusting it
          alone would have reported "never archived" about a page that was.
        """
        direct = await self._wayback_via_capture_url(target, timestamp)
        if direct is not None:
            return direct
        api = (
            "http://archive.org/wayback/available?url="
            f"{urllib.parse.quote(target, safe='')}&timestamp={urllib.parse.quote(str(timestamp))}"
        )
        ladder = self._get_fetch_ladder()
        last_error = "no wayback capture near that timestamp"
        body_sample = ""
        for attempt in range(1, _WAYBACK_ATTEMPTS + 1):
            if attempt > 1:
                await asyncio.sleep(_WAYBACK_RETRY_SECONDS)
            try:
                result = await ladder.fetch_document(api, sdk=self, skip_cache=True)
            except Exception as exc:  # noqa: BLE001 - upstream failure, reported as such
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            raw = (getattr(result, "markdown", None) or "") if result is not None else ""
            body_sample = raw[:200]
            try:
                payload = json.loads(raw)
            except Exception:  # noqa: BLE001 - a non-JSON body is an upstream problem
                last_error = "wayback availability API did not return JSON"
                continue
            closest = ((payload.get("archived_snapshots") or {}).get("closest") or {})
            if not closest.get("url"):
                last_error = "no wayback capture near that timestamp"
                continue
            return {
                "url": target,
                "timestamp": timestamp,
                "available": bool(closest.get("available", True)),
                "snapshot_url": closest["url"],
                "snapshot_timestamp": closest.get("timestamp"),
                "status": closest.get("status"),
                "resolved_by": "availability_api",
                "attempts": attempt,
            }
        return {
            "url": target, "timestamp": timestamp, "available": False,
            "error": last_error, "attempts": _WAYBACK_ATTEMPTS,
            "body": body_sample,
        }

    async def wayback_compare(
        self, target: str, first_timestamp: str, second_timestamp: str,
    ) -> Dict[str, Any]:
        """WATCH-17 (half 2): what changed on *target* between two dates.

        Resolves both Wayback captures and diffs them with the same
        `compare_pages` every other comparison uses. Deterministic and
        re-runnable forever, because both sides are fixed points in time --
        which is the only self-verifying form a change-detector can take.
        """
        first, second = await asyncio.gather(
            self.wayback_snapshot(target, first_timestamp),
            self.wayback_snapshot(target, second_timestamp),
        )
        missing = [s for s in (first, second) if not s.get("snapshot_url")]
        if missing:
            return {
                "url": target, "compared": False,
                "reason": "wayback has no capture for one of the two timestamps",
                "first": first, "second": second,
            }
        comparison = await self.compare_pages(
            first["snapshot_url"], second["snapshot_url"], archive=False,
        )
        return {
            "url": target, "compared": comparison.get("compared", False),
            "first": first, "second": second, **comparison,
        }

    async def compile(
        self,
        target: str,
        goal: Optional[str] = None,
        credentials: Optional[Dict[str, str]] = None,
        mode: str = "stealth",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        browserbase_project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.orchestrator.compile(
            target,
            goal=goal,
            credentials=credentials,
            mode=mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            browserbase_project_id=browserbase_project_id,
        )


    async def mount(
        self,
        target: str,
        goal: Optional[str] = None,
        credentials: Optional[Dict[str, str]] = None,
        probe: str = "auto",
        mode: str = "stealth",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        browserbase_project_id: Optional[str] = None,
        allow_direct_html: bool = True,
    ) -> Dict[str, Any]:
        # O4: mount() deliberately does NOT schedule the registry sweep, even
        # though run() and start() do. A registry-discovered server carries no
        # trust decision, so ``compile_available_capabilities_report()`` yields
        # ZERO capabilities from it at any catalog size (measured: 0 at 25, 60,
        # 80 and 123 specs) -- scheduling here would add concurrent network I/O
        # to the most latency-sensitive path in the SDK and buy nothing that
        # this mount could use. ``run()`` calls mount() underneath, so an agent
        # run still has the sweep in flight; a caller driving mount() directly
        # gets it from ``start()``/``async with`` or by awaiting
        # ``mcp_registry_ready()``.
        return await self.orchestrator.mount(
            target,
            goal=goal,
            credentials=credentials,
            probe=probe,
            mode=mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            browserbase_project_id=browserbase_project_id,
            allow_direct_html=allow_direct_html,
        )

    async def _mount_legacy(
        self,
        target: str,
        goal: Optional[str] = None,
        credentials: Optional[Dict[str, str]] = None,
        probe: str = "auto",
        mode: str = "stealth",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        browserbase_project_id: Optional[str] = None,
        scout_result: Optional[tuple] = None,
        allow_cache: bool = True,
    ) -> Dict[str, Any]:
        """Open a persistent session and expose a canonical capability catalog."""
        if probe not in {"off", "auto", "always"}:
            raise ValueError("probe must be one of: off, auto, always")
        result = await self._export_dynamic_tools_legacy(
            target,
            goal=goal or "explore",
            credentials=credentials,
            mode=mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            browserbase_project_id=browserbase_project_id,
            scout_result=scout_result,
            allow_cache=allow_cache,
        )
        session_id = result["session_id"]
        session = self.kernel.sessions.get(session_id, {})
        capabilities = session.get("capabilities")
        if isinstance(capabilities, list):
            self._index_session_capabilities(session)
        else:
            capabilities = self._sync_session_capabilities(session_id)
        route_plan = session.get("route_plan")
        if not isinstance(route_plan, dict):
            route_plan = plan_route(capabilities, goal=goal)
            session["route_plan"] = route_plan
        mounted = {
            "session_id": session_id,
            "target": target,
            "status": "mounted",
            "tools": result.get("tools", []),
            "capabilities": capabilities,
            "route_plan": route_plan,
            "resources": self._session_resource_names(session_id),
            "browser_launched": result.get("browser_launched", False),
            "execution_context": result.get("execution_context"),
        }
        if isinstance(session.get("h8_memory_summary"), dict):
            mounted["h8_memory_summary"] = session["h8_memory_summary"]
        if probe == "always" or (
            probe == "auto" and self._mount_auto_probe_should_run(capabilities, route_plan)
        ):
            probe_decision = await self._run_probe_loop_bounded(
                target, session, self._probe_budget()
            )
            await self._finish_probe_lifecycle(session_id, session)
            self._promote_probe_capabilities_into_registry(session_id, probe_decision)
            probe_payload = probe_decision.to_dict()
            session["probe_result"] = probe_payload
            mounted["probe_result"] = probe_payload
            mounted["replay_trace_id"] = probe_decision.replay_trace_id
            mounted["capabilities"] = session.get("capabilities", capabilities)
            mounted["route_plan"] = session.get("route_plan", route_plan)
        return mounted

    async def probe(
        self,
        target: str,
        goal: Optional[str] = None,
        credentials: Optional[Dict[str, str]] = None,
        mode: str = "stealth",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        browserbase_project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Mount a target and summarize direct tools discovered by browser probing.

        `probe()` is the SDK product surface for "browser as scout": Hydra may
        launch a governed browser session to observe app state, cookies, XHR,
        forms, and route structure, but the method does not execute a generated
        capability.  Callers receive the mounted session plus a split between
        direct machine-usable capabilities and browser-action fallbacks.
        """
        mount_result = await self.mount(
            target,
            goal=goal or "probe capabilities",
            credentials=credentials,
            probe="off",
            mode=mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            browserbase_project_id=browserbase_project_id,
            # Browser-as-scout: never let the tier-D static-HTML rung pre-empt
            # the browser session this surface exists to observe (a
            # content-bearing HTML shell whose data arrives by XHR).
            allow_direct_html=False,
        )
        capabilities = mount_result.get("capabilities", [])
        route_plan = mount_result.get("route_plan") or {}
        session_id = str(mount_result.get("session_id") or "")
        session = self.kernel.sessions.get(session_id)
        probe_session = session if session is not None else {
            "capabilities": capabilities,
            "route_plan": route_plan,
        }
        # Drive the real observe->promote->verify->stop loop (Task 8 Wave 3):
        # this is a decision-only no-op when a sufficient structured route
        # already exists, and otherwise governs a bounded, read-only-only
        # browser pass through the already-mounted session's page/sniffer.
        probe_decision = await self._run_probe_loop_bounded(
            target, probe_session, self._probe_budget()
        )
        if session is not None:
            await self._finish_probe_lifecycle(session_id, session)
            self._promote_probe_capabilities_into_registry(session_id, probe_decision)
            capabilities = session.get("capabilities", capabilities)
            route_plan = session.get("route_plan", route_plan)
        direct_capabilities = self._direct_probe_capabilities(capabilities)
        browser_action_capabilities = self._browser_action_capabilities(capabilities)
        probe_summary = self._probe_summary(
            direct_capabilities=direct_capabilities,
            browser_action_capabilities=browser_action_capabilities,
            route_plan=route_plan,
            browser_launched=bool(mount_result.get("browser_launched", False)),
        )
        probe_payload = probe_decision.to_dict()
        if session is not None:
            session["capabilities"] = capabilities
            if isinstance(route_plan, dict):
                session["route_plan"] = route_plan
            self._index_session_capabilities(session)
            session["probe_result"] = probe_payload
            self._store_session_probe_memory(
                session_id,
                direct_capabilities=direct_capabilities,
                browser_action_capabilities=browser_action_capabilities,
                probe_summary=probe_summary,
                probe_result=probe_payload,
            )
            self._persist_session_probe_memory(session_id)

        result = dict(mount_result)
        result["capabilities"] = capabilities
        result["route_plan"] = route_plan
        result.update(
            {
                "status": "probed",
                "direct_capabilities": direct_capabilities,
                "browser_action_capabilities": browser_action_capabilities,
                "probe_summary": probe_summary,
                "probe_result": probe_payload,
                "replay_trace_id": probe_decision.replay_trace_id,
            }
        )
        return result

    async def call_tool(
        self,
        session_id: str,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return await self.orchestrator.call_tool(
            session_id,
            tool_name,
            arguments=arguments,
        )


    async def refresh(self, session_id: str) -> Dict[str, Any]:
        return await self.orchestrator.refresh(session_id)


    def _collect_native_head_capabilities(
        self,
        session_id: str,
        tree_results: Dict[str, Any],
        api_results: Optional[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        session = self.kernel.sessions.get(session_id) or {}
        namespace = namespace_from_target(str(session.get("target") or session_id))
        fallback_chain = self._capability_fallback_chain()
        capabilities: List[Dict[str, Any]] = []

        scout_compile = getattr(self.scout, "compile_capabilities", None)
        if callable(scout_compile) and isinstance(api_results, dict):
            try:
                capabilities.extend(
                    cap
                    for cap in scout_compile(
                        api_results,
                        namespace=namespace,
                        fallback_chain=fallback_chain,
                        archive=self.archive,
                    )
                    if isinstance(cap, dict)
                )
            except Exception as exc:
                session.setdefault("events", []).append(
                    {
                        "source": "H1",
                        "event": "capability_compile_failed",
                        "reason": exc.__class__.__name__,
                    }
                )

        compiler_compile = getattr(self.compiler, "compile_capabilities", None)
        if callable(compiler_compile):
            try:
                capabilities.extend(
                    cap
                    for cap in compiler_compile(
                        tree_results,
                        namespace=namespace,
                        fallback_chain=fallback_chain,
                    )
                    if isinstance(cap, dict)
                )
            except Exception as exc:
                session.setdefault("events", []).append(
                    {
                        "source": "H2",
                        "event": "capability_compile_failed",
                        "reason": exc.__class__.__name__,
                    }
                )

        sniffer = session.get("sniffer", self._get_session_sniffer(session_id))
        sniffer_compile = getattr(sniffer, "compile_capabilities", None)
        if callable(sniffer_compile):
            try:
                capabilities.extend(
                    cap
                    for cap in sniffer_compile(
                        namespace=namespace,
                        fallback_chain=fallback_chain,
                    )
                    if isinstance(cap, dict)
                )
            except Exception as exc:
                session.setdefault("events", []).append(
                    {
                        "source": "H3",
                        "event": "capability_compile_failed",
                        "reason": exc.__class__.__name__,
                    }
                )

        return self._dedupe_capabilities(capabilities)

    @staticmethod
    def _capability_fallback_chain() -> List[str]:
        return [
            "existing_mcp_or_api",
            "embedded_app_data",
            "observed_xhr",
            "static_extract",
            "browser_probe",
            "browser_action",
        ]

    @staticmethod
    def _index_session_capabilities(session: Dict[str, Any]) -> None:
        index: Dict[str, str] = {}
        for capability in session.get("capabilities", []):
            tool = str(capability.get("tool_name") or "")
            for key in ("id", "name", "tool_name"):
                value = capability.get(key)
                if value and tool:
                    index[str(value)] = tool
        session["capability_index"] = index

    @staticmethod
    def _domain_from_target(target: str) -> str:
        parsed = urllib.parse.urlparse(str(target or ""))
        return parsed.netloc or str(target or "")

    @staticmethod
    def _stable_json_hash(value: Any) -> str:
        safe_value = redact_secrets(value)
        encoded = json.dumps(safe_value, sort_keys=True, default=str)
        return hashlib.sha256(encoded.encode("utf-8", errors="replace")).hexdigest()

    @classmethod
    def _capability_drift_fingerprint(cls, capability: Dict[str, Any]) -> Dict[str, Any]:
        """Return a redaction-safe fingerprint for H8 capability drift checks."""
        raw_meta = capability.get("meta")
        meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        identity = capability.get("identity")
        if not isinstance(identity, dict):
            raw_identity = meta.get("identity")
            identity = raw_identity if isinstance(raw_identity, dict) else {}
        return {
            "schema_hash": cls._stable_json_hash(capability.get("input_schema") or {}),
            "output_schema_hash": cls._stable_json_hash(capability.get("output_schema") or {}),
            "source_type": str(capability.get("source_type") or ""),
            "side_effect": str(capability.get("side_effect") or ""),
            "verifier_hash": cls._stable_json_hash(capability.get("verifier") or {}),
            "identity_hash": cls._stable_json_hash(identity),
            "dom_path_hash": cls._stable_json_hash(
                identity.get("tree_path") or identity.get("selector") or ""
            ),
        }

    def _persist_capability_drift_fingerprints(
        self,
        domain: str,
        capabilities: List[Dict[str, Any]],
    ) -> None:
        save = getattr(self.archive, "save_drift_fingerprint", None)
        if not callable(save):
            return
        for capability in capabilities:
            if not isinstance(capability, dict):
                continue
            capability_id = capability.get("id")
            if not capability_id:
                continue
            save(domain, str(capability_id), self._capability_drift_fingerprint(capability))

    def _rotate_drifted_capability_ids(
        self,
        domain: str,
        capabilities: List[Dict[str, Any]],
    ) -> None:
        """Mint and register a new stable id for a capability that drifted in place.

        A "true in-place drift" is a capability whose declared ``id`` is the
        *same* one H8 already has a drift fingerprint for (a prior mount saw
        and fingerprinted this exact id), but whose freshly recomputed
        fingerprint no longer matches what was stored. That is distinct from
        a brand-new capability id appearing for the first time (no prior
        fingerprint to compare against), which is left untouched here.

        Must run *before* :meth:`_persist_capability_drift_fingerprints`
        overwrites the stored fingerprint, otherwise drift can never be
        observed. Never raises — a missing/None archive or any lookup
        failure degrades to a no-op (H8 §7-C Task 5).
        """
        get_fingerprints = getattr(self.archive, "get_drift_fingerprints", None)
        detect_drift = getattr(self.archive, "detect_capability_drift", None)
        map_id = getattr(self.archive, "map_capability_id", None)
        if not callable(get_fingerprints) or not callable(detect_drift) or not callable(map_id):
            return
        try:
            previously_fingerprinted = {
                str(record.get("capability_id"))
                for record in (get_fingerprints(domain) or [])
                if isinstance(record, dict) and record.get("capability_id")
            }
        except Exception:
            return
        if not previously_fingerprinted:
            return
        for capability in capabilities:
            if not isinstance(capability, dict):
                continue
            old_id = str(capability.get("id") or "")
            if not old_id or old_id not in previously_fingerprinted:
                continue
            try:
                fingerprint = self._capability_drift_fingerprint(capability)
                if not detect_drift(domain, old_id, fingerprint):
                    continue
                raw_meta = capability.get("meta")
                meta: Dict[str, Any] = (
                    raw_meta if isinstance(raw_meta, dict) else {}
                )
                new_id = _stable_capability_id(
                    str(capability.get("namespace") or ""),
                    str(capability.get("tool_name") or capability.get("name") or ""),
                    str(capability.get("source_type") or ""),
                    meta,
                )
                if new_id and new_id != old_id:
                    map_id(domain, old_id, new_id, reason="drift")
            except Exception:
                continue

    def _cached_capabilities_match_h8_memory(
        self,
        domain: str,
        cached_profile: Optional[Dict[str, Any]],
    ) -> bool:
        if not cached_profile:
            return True
        get_fingerprints = getattr(self.archive, "get_drift_fingerprints", None)
        detect_drift = getattr(self.archive, "detect_capability_drift", None)
        if not callable(get_fingerprints) or not callable(detect_drift):
            return True
        stored = {
            str(record.get("capability_id"))
            for record in (get_fingerprints(domain) or [])
            if isinstance(record, dict) and record.get("capability_id")
        }
        if not stored:
            return True
        capabilities = cached_profile.get("capabilities")
        if not isinstance(capabilities, list):
            return True
        for capability in capabilities:
            if not isinstance(capability, dict) or not capability.get("id"):
                continue
            capability_id = str(capability["id"])
            if capability_id not in stored:
                continue
            if detect_drift(domain, capability_id, self._capability_drift_fingerprint(capability)):
                return False
        return True

    def _hydrate_session_h8_memory(
        self,
        session: Dict[str, Any],
        domain: str,
    ) -> Dict[str, int]:
        export_memory = getattr(self.archive, "export_memory", None)
        memory_stats = getattr(self.archive, "memory_stats", None)
        if not callable(export_memory) or not callable(memory_stats):
            return {}
        bundle = export_memory(domain)
        summary = memory_stats(domain)
        session["h8_memory"] = {
            "auth_patterns": bundle.get("auth_patterns", []),
            "verified_workflows": bundle.get("verified_workflows", []),
            "crawl_map": bundle.get("crawl_map"),
            "drift_fingerprints": bundle.get("drift_fingerprints", []),
            "id_maps": bundle.get("id_maps", []),
        }
        session["h8_memory_summary"] = summary
        return summary

    def _compiled_form_from_session(self, session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Derive H2's pre-redaction compiled-form shape from the live AXTree.

        Reuses H2's own `_iter_form_nodes`/`_form_parts` tree-walking (the same
        helpers `_h2_form_tool` uses before it hashes field names into
        `name_hash` for storage) rather than re-implementing form discovery.
        Only the first discovered form is considered — sufficient for the
        single-login-form case this slice targets.
        """
        axtree = session.get("axtree") if isinstance(session, dict) else None
        if not isinstance(axtree, dict):
            return None
        try:
            form_nodes = self.compiler._iter_form_nodes(axtree)
            if not form_nodes:
                return None
            parts = self.compiler._form_parts(form_nodes[0]) or {}
        except Exception:
            return None
        inputs = parts.get("inputs") or []
        fields = [
            {
                "name": str(node.get("name") or node.get("placeholder") or "").strip(),
                "role": str(node.get("role") or ""),
                "field_type": str(node.get("type") or node.get("field_type") or "").lower(),
            }
            for node in inputs
            if isinstance(node, dict)
        ]
        if not fields:
            return None
        buttons = parts.get("buttons") or []
        button_node = buttons[0] if buttons and isinstance(buttons[0], dict) else {}
        button = {
            "name": str(button_node.get("name") or "submit").strip(),
            "role": str(button_node.get("role") or "button"),
        }
        return {"fields": fields, "button": button}

    async def _replay_verified_workflow(
        self,
        session_id: str,
        workflow_id: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Replay an H8-verified workflow internally by its stable ``workflow_id``.

        Resolves each step's ``capability_id`` through
        ``archive.current_capability_id`` *before* dispatching, so a workflow
        keeps working across capability id rotation/drift (H8 §7-C Task 5).
        Dispatch reuses the exact same low-level path ``call_tool`` uses for a
        plain capability (``MCPAdapter.call_tool``) rather than duplicating
        execution logic. Internal-only: not exposed as a public SDK surface in
        this slice (see §7-H for the public `hydra_aci.workflows` namespace).
        """
        session = self.kernel.sessions.get(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")
        h8_memory = session.get("h8_memory") if isinstance(session, dict) else None
        workflows = h8_memory.get("verified_workflows") if isinstance(h8_memory, dict) else None
        workflow_entry = next(
            (
                entry
                for entry in (workflows or [])
                if isinstance(entry, dict) and str(entry.get("workflow_id")) == workflow_id
            ),
            None,
        )
        if workflow_entry is None:
            return {
                "workflow_id": workflow_id,
                "attempted": False,
                "success": False,
                "reason": "workflow_not_found",
                "steps": [],
            }

        raw_workflow = workflow_entry.get("workflow")
        workflow: Dict[str, Any] = (
            raw_workflow if isinstance(raw_workflow, dict) else {}
        )
        raw_steps = workflow.get("steps")
        steps: List[Any] = raw_steps if isinstance(raw_steps, list) else []
        domain = self._domain_from_target(str(session.get("target") or session_id))

        from .adapters.mcp import MCPAdapter

        adapter = MCPAdapter(self)
        step_results: List[Dict[str, Any]] = []
        success = True
        for step in steps:
            if not isinstance(step, dict):
                continue
            stale_capability_id = str(step.get("capability_id") or "")
            resolved_capability_id = self.archive.current_capability_id(domain, stale_capability_id)
            resolved_tool = self._resolve_capability_tool_name(session, resolved_capability_id)
            step_result = await adapter.call_tool(session_id, resolved_tool, arguments)
            step_results.append(
                {
                    "capability_id": resolved_capability_id,
                    "tool_name": resolved_tool,
                    "result": step_result,
                }
            )
            if isinstance(step_result, dict) and step_result.get("isError"):
                success = False

        return {
            "workflow_id": workflow_id,
            "attempted": True,
            "success": success,
            "steps": step_results,
        }

    async def _maybe_replay_auth_pattern(
        self,
        session: Dict[str, Any],
        domain: str,
        credentials: Optional[Dict[str, str]],
    ) -> Optional[Dict[str, Any]]:
        """Best-effort H8 auth-pattern replay — never raises into compile()/mount().

        Gated on both a supplied credentials dict and at least one stored H8
        auth pattern for *domain*. Matches the pattern against the session's
        freshly compiled form and replays it through the existing H5/H6
        primitives (`hydra_aci/auth_replay.py`). Any failure is recorded as an
        `auth_replay_failed` event rather than propagated, matching the
        `capability_compile_failed` guard idiom used elsewhere in this module.
        """
        h8_memory = session.get("h8_memory") if isinstance(session, dict) else None
        if not credentials or not isinstance(h8_memory, dict) or not h8_memory.get("auth_patterns"):
            return None
        try:
            compiled_form = self._compiled_form_from_session(session)
            if not compiled_form:
                return None
            session["compiled_form"] = compiled_form
            enclave = session.get("enclave")
            page = getattr(enclave, "page", None) if enclave is not None else None
            camouflage = session.get("camouflage")
            session_id = str(session.get("session_id") or "")
            result = await replay_auth_pattern(
                session,
                self.archive,
                domain,
                camouflage,
                self.vault,
                page,
                credentials,
                session_id,
            )
            session["auth_replay_result"] = result
            return result
        except Exception as exc:
            session.setdefault("events", []).append(
                {
                    "source": "H8",
                    "event": "auth_replay_failed",
                    "reason": exc.__class__.__name__,
                }
            )
            return None

    def _restore_session_capability_memory(
        self,
        session_id: str,
        cached_profile: Optional[Dict[str, Any]],
    ) -> bool:
        session = self.kernel.sessions.get(session_id)
        if not session or not cached_profile:
            return False
        capabilities = cached_profile.get("capabilities")
        restored = False
        if isinstance(capabilities, list):
            session["capabilities"] = capabilities
            self._index_session_capabilities(session)
            restored = True
        route_plan = cached_profile.get("route_plan")
        if isinstance(capabilities, list) and isinstance(route_plan, dict):
            session["route_plan"] = route_plan
            restored = True
        probe_memory = cached_profile.get("probe_memory")
        if isinstance(probe_memory, dict):
            session["probe_memory"] = probe_memory
            direct_capabilities = probe_memory.get("direct_capabilities")
            browser_action_capabilities = probe_memory.get("browser_action_capabilities")
            probe_summary = probe_memory.get("probe_summary")
            probe_result = probe_memory.get("probe_result")
            if isinstance(direct_capabilities, list):
                session["direct_capabilities"] = direct_capabilities
            if isinstance(browser_action_capabilities, list):
                session["browser_action_capabilities"] = browser_action_capabilities
            if isinstance(probe_summary, dict):
                session["probe_summary"] = probe_summary
            if isinstance(probe_result, dict):
                session["probe_result"] = probe_result
            restored = True
        return restored

    @staticmethod
    def _verified_workflow_capabilities(
        session: Dict[str, Any],
        domain: str,
    ) -> List[Dict[str, Any]]:
        """Turn stored H8 verified workflows into route-planner pseudo-capabilities.

        Reads the already-hydrated ``session["h8_memory"]["verified_workflows"]``
        (populated by ``_hydrate_session_h8_memory``) rather than hitting the
        archive again. Each workflow becomes a ``source_type="verified_workflow"``
        capability whose ``tool_name`` is ``workflow_<workflow_id>`` — the stable
        id ``call_tool`` dispatches on for replay (see ``_replay_verified_workflow``).
        """
        h8_memory = session.get("h8_memory") if isinstance(session, dict) else None
        workflows = h8_memory.get("verified_workflows") if isinstance(h8_memory, dict) else None
        capabilities: List[Dict[str, Any]] = []
        for entry in workflows or []:
            if not isinstance(entry, dict):
                continue
            workflow_id = str(entry.get("workflow_id") or "").strip()
            if not workflow_id:
                continue
            raw_workflow = entry.get("workflow")
            workflow: Dict[str, Any] = (
                raw_workflow if isinstance(raw_workflow, dict) else {}
            )
            raw_preconditions = workflow.get("preconditions")
            preconditions: List[Any] = (
                raw_preconditions if isinstance(raw_preconditions, list) else []
            )
            raw_postconditions = workflow.get("postconditions")
            postconditions: List[Any] = (
                raw_postconditions if isinstance(raw_postconditions, list) else []
            )
            raw_steps = workflow.get("steps")
            steps: List[Any] = raw_steps if isinstance(raw_steps, list) else []
            tool_name = f"workflow_{workflow_id}"
            capabilities.append(
                {
                    "id": f"cap_workflow_{workflow_id}",
                    "name": f"{domain}__{tool_name}",
                    "namespace": domain,
                    "description": f"Replay verified workflow {workflow_id}",
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                    "output_schema": None,
                    "source_type": "verified_workflow",
                    "auth_required": False,
                    "side_effect": "read",
                    "confidence": 0.99,
                    "verifier": {
                        "type": "verified_workflow",
                        "checks": [str(item) for item in (*preconditions, *postconditions)],
                    },
                    "fallback_chain": [],
                    "redaction_policy": {},
                    "tool_name": tool_name,
                    "meta": {"workflow_id": workflow_id, "steps": steps},
                }
            )
        return capabilities

    async def _attach_mcp_app_capabilities(
        self, session_id: str, goal: Optional[str] = None
    ) -> bool:
        """Compile upstream MCP tools and attach them to the session.

        When ``goal`` is given, upstream tools are attached lazily/on
        demand: only capabilities whose name/description/namespace overlap
        the goal's own words are attached, so a session doesn't get every
        configured upstream app's whole tool catalog wired in just because
        one of them happens to be relevant.

        When ``goal`` is absent, or when it shares no vocabulary with any
        compiled tool, admission falls back to at most
        ``MAX_MCP_CAPABILITIES_PER_APP`` capabilities per upstream server
        (O4-D6). It is a per-SERVER cap, so every configured app stays
        reachable and the session is never stranded with zero upstream
        capabilities -- but "no goal" no longer means "no limit", which is
        what made this filter inert on the mount path. Whenever admission
        holds anything back it appends a ``capability_admission_bounded``
        event to the session, so the bound is visible rather than silent.
        """
        session = self.kernel.sessions.get(session_id)
        if not session:
            return False
        bridge = getattr(self, "mcp_app_bridge", None)
        if bridge is None:
            return False
        try:
            report = await bridge.compile_available_capabilities_report()
            capabilities = report.capabilities
        except Exception as exc:
            session.setdefault("events", []).append(
                {
                    "source": "mcp_app_bridge",
                    "event": "capability_import_failed",
                    "reason": exc.__class__.__name__,
                }
            )
            return False
        failures = [failure.to_safe_dict() for failure in report.failures]
        attached_capabilities, admission_reason = _admit_mcp_capabilities(capabilities, goal)
        dropped = len(capabilities) - len(attached_capabilities)
        if dropped > 0:
            # Never silent: an operator reading the session must be able to see
            # that upstream tools existed and were held out, and why.
            session.setdefault("events", []).append(
                {
                    "source": "mcp_app_bridge",
                    "event": "capability_admission_bounded",
                    "reason": admission_reason,
                    "imported": len(capabilities),
                    "attached": len(attached_capabilities),
                    "dropped": dropped,
                    "per_app_cap": MAX_MCP_CAPABILITIES_PER_APP,
                }
            )
        session["mcp_app_summary"] = {
            "configured_apps": len(getattr(bridge, "specs", {}) or {}),
            "imported_capabilities": len(capabilities),
            "attached_capabilities": len(attached_capabilities),
            "denied_apps": sum(
                1
                for failure in report.failures
                if failure.code in {"trust_required", "missing_environment"}
            ),
            "failed_apps": sum(
                1
                for failure in report.failures
                if failure.code not in {"trust_required", "missing_environment"}
            ),
        }
        for failure in failures:
            session.setdefault("events", []).append(
                {
                    "source": "mcp_app_bridge",
                    "event": "capability_import_denied",
                    "failure": failure,
                }
            )
        if not attached_capabilities:
            return False
        existing = [
            cap for cap in session.get("head_capabilities", []) or [] if isinstance(cap, dict)
        ]
        session["head_capabilities"] = self._dedupe_capabilities([*existing, *attached_capabilities])
        return True

    async def _execute_registry_entry(
        self,
        session_id: str,
        session: Dict[str, Any],
        entry: ExecutableCapability,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        meta = binding_execution_metadata(entry.binding)
        meta["capability_id"] = entry.descriptor.capability_id
        meta["semantic_fingerprint"] = entry.descriptor.semantic_fingerprint
        meta["side_effect"] = entry.descriptor.side_effect.value
        # Registry-resolvable name so a paused call can be re-issued verbatim on
        # resume (leading underscore keeps it out of the capability fingerprint).
        meta["_resume_tool_name"] = entry.descriptor.name
        action = str(meta.get("action") or "")

        if action in {"mcp_app_call", "verified_workflow"}:
            _effect, decision = self.executor.authorize(
                meta,
                arguments,
                session_id,
            )
            if not decision.allowed:
                return self.executor._pending_human(
                    decision,
                    tool_meta=meta,
                    arguments=arguments,
                    session_id=session_id,
                )
            if action == "mcp_app_call":
                return await self.mcp_app_bridge.call_tool(
                    entry.descriptor.name,
                    arguments,
                )
            workflow_id = str(meta.get("workflow_id") or "")
            if not workflow_id and entry.descriptor.name.startswith("workflow_"):
                workflow_id = entry.descriptor.name[len("workflow_"):]
            if not workflow_id:
                return {
                    "success": False,
                    "error": "Workflow binding has no workflow_id",
                }
            return await self._replay_verified_workflow(
                session_id,
                workflow_id,
                arguments,
            )

        await self._open_page_if_action_creates_one(session, action)
        enclave = session.get("enclave")
        page = getattr(enclave, "page", None)
        result = await self.executor.execute(page, meta, arguments, session_id)
        if result.get("success") and action in {"click", "type", "id_click"}:
            # Skip when the agent loop owns the post-nav recompile: it runs
            # refresh_schemas(settle=True) right after this returns, so doing it
            # here too made one click pay for TWO full compile_tree runs in series
            # (each up to 60s) -- a measured contributor to the 87-103s/step heavy
            # tail on the live board. The loop's version is strictly better
            # (settle=True waits for streamed content). The direct execute()/MCP
            # path does not set the flag and still recompiles here, so a stale
            # tool menu after a click is still prevented for those callers.
            if not session.get("_loop_owns_post_nav_recompile"):
                await self.refresh_schemas(session_id)
        return result

    @staticmethod
    def _capability_policy_meta(
        session: Dict[str, Any], requested: str, resolved: str
    ) -> Dict[str, Any]:
        for capability in session.get("capabilities", []) or []:
            if not isinstance(capability, dict):
                continue
            if not {requested, resolved}.intersection(
                {
                    str(capability.get("id") or ""),
                    str(capability.get("name") or ""),
                    str(capability.get("tool_name") or ""),
                }
            ):
                continue
            meta = dict(capability.get("meta") or {})
            meta.setdefault("action", "workflow_replay" if requested.startswith("workflow_") else "mcp_app_call")
            meta["capability_id"] = str(capability.get("id") or requested)
            meta.setdefault("side_effect", capability.get("side_effect"))
            return meta
        return {
            "action": "workflow_replay" if requested.startswith("workflow_") else "mcp_app_call",
            "capability_id": requested,
        }

    async def resume(
        self,
        session_id: str,
        *,
        approve: bool,
        resume_id: Optional[str] = None,
        mfa_code: Optional[str] = None,
        max_steps: int = 10,
        policy: Optional["PolicyCallable"] = None,
    ) -> Dict[str, Any]:
        """Resume a run paused for a human (financial/destructive/ MFA).

        ``approve=False`` cancels and closes the session. ``approve=True`` grants
        the exact one-shot approval for the pending call (for a financial/
        destructive pause) or accepts the MFA outcome, then re-issues the call
        and continues the autonomous loop for the remaining budget.
        """
        session = self.kernel.sessions.get(session_id)
        if not session:
            durable = self.durable_run_status(session_id)
            if durable is not None and durable.get("resumable"):
                return {
                    "status": "error",
                    "error": "runtime_session_expired",
                    "session_id": session_id,
                    "durable_status": durable,
                }
            return {"status": "error", "error": "session_not_found", "session_id": session_id}
        record = session.get("_pending_human")
        if not record:
            return {"status": "error", "error": "no_pending_action", "session_id": session_id}
        pending = record["pending"]
        if resume_id is not None and resume_id != pending.resume_id:
            return {"status": "error", "error": "resume_id_mismatch", "session_id": session_id}

        # The pin is single-use: consume it before acting so a duplicate resume
        # (or a stale token) cannot re-trigger the gated call.
        session.pop("_pending_human", None)
        session["_pinned"] = False
        store = self._get_run_store()
        if store is not None:
            try:
                store.clear_pending(session_id)
            except Exception as exc:  # noqa: BLE001 - never block a resume on persistence
                logger.warning(
                    "SDK: failed to clear durable pending state (%s).",
                    exc.__class__.__name__,
                )

        if not approve:
            await self.close_session(session_id)
            cancelled = {
                "status": "cancelled_by_human",
                "session_id": session_id,
                "kind": pending.kind.value,
            }
            self._journal_run_result(
                cancelled,
                goal=str(session.get("goal") or ""),
                target=str(session.get("target") or ""),
                fallback_run_id=session_id,
            )
            return cancelled

        if pending.kind is not PendingKind.MFA:
            # Grant the exact, call-bound approval so the re-issued financial/
            # destructive call passes the mutation gate exactly once. The call is
            # re-issued right away, so the grant is short-lived: if it does not
            # run, nothing later in the hour can spend it.
            ttl = float(getattr(self.config, "human_pause_timeout_seconds", 3600.0))
            self.mutation_approvals.grant(
                session_id,
                pending.tool_name,
                record.get("arguments") or {},
                ttl_seconds=min(ttl, 60.0),
            )
        elif mfa_code:
            # Best-effort: hand the code to H7 so its next checkpoint can submit
            # it (H6/H5 own the actual page write). If no seam is available the
            # re-issue below still works when the human solved it in-browser.
            router = getattr(self, "router", None)
            submit = getattr(router, "submit_mfa_code", None)
            if callable(submit):
                try:
                    maybe = submit(session.get("enclave"), mfa_code)
                    if inspect.isawaitable(maybe):
                        await maybe
                except Exception:  # noqa: BLE001 - never fail resume on a best-effort inject
                    logger.debug("resume: MFA code submission seam failed; relying on re-issue.")

        resumed = await self.orchestrator.resume_agent_loop(
            session_id, record, max_steps=max_steps, policy=policy
        )
        self._journal_run_result(
            resumed,
            goal=str(session.get("goal") or ""),
            target=str(session.get("target") or ""),
            max_steps=max_steps,
            fallback_run_id=session_id,
        )
        return resumed

    def approve_tool(
        self,
        session_id: str,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        ttl_seconds: float = 60.0,
    ) -> Dict[str, Any]:
        """Grant one exact, short-lived approval for a mounted capability call."""
        session = self.kernel.sessions.get(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")
        args = arguments or {}
        domain = self._domain_from_target(str(session.get("target") or session_id))
        resolved = (
            tool_name
            if tool_name.startswith("workflow_")
            else self._resolve_capability_tool_name_via_h8_id_map(session, domain, tool_name)
        )
        registry = session.get("capability_registry")
        entry = (
            registry.get(tool_name) or registry.get(resolved)
            if isinstance(registry, CapabilityRegistry)
            else None
        )
        if entry is not None:
            meta = binding_execution_metadata(entry.binding)
            meta["capability_id"] = entry.descriptor.capability_id
            meta["semantic_fingerprint"] = entry.descriptor.semantic_fingerprint
            meta["side_effect"] = entry.descriptor.side_effect.value
        else:
            meta = self._capability_policy_meta(session, tool_name, resolved)
        record = self.mutation_approvals.grant(
            session_id,
            capability_fingerprint(meta),
            args,
            ttl_seconds=ttl_seconds,
        )
        return {
            "session_id": record.session_id,
            "capability_id": record.capability_id,
            "argument_hash": record.argument_hash,
            "expires_at": record.expires_at,
        }
    @staticmethod
    def _is_mcp_app_tool(session: Dict[str, Any], tool_name: str) -> bool:
        for capability in session.get("capabilities", []) or []:
            if not isinstance(capability, dict):
                continue
            if tool_name not in {
                capability.get("id"),
                capability.get("name"),
                capability.get("tool_name"),
            }:
                continue
            raw_meta = capability.get("meta")
            meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            return capability.get("source_type") == "mcp_app" or meta.get("action") == "mcp_app_call"
        return False

    def _sync_session_capabilities(self, session_id: str) -> List[Dict[str, Any]]:
        session = self.kernel.sessions.get(session_id)
        if not session:
            return []
        namespace = namespace_from_target(str(session.get("target") or session_id))
        domain = self._domain_from_target(str(session.get("target") or session_id))
        fallback_chain = self._capability_fallback_chain()
        # Canonical seed: the raw candidate tools most recently compiled by
        # H1-H4 (schema_engine.compile_schema / sniffer merges / warm-cache
        # rehydration). This is a private staging field, never
        # ``session["jit_tools"]`` -- that key is only ever WRITTEN below, as
        # a regenerated projection of whatever the registry actually installs.
        seed_tools = [
            tool for tool in (session.get("_registry_seed_tools") or []) if isinstance(tool, dict)
        ]
        compile_capabilities = getattr(self.schema_engine, "compile_capabilities", None)
        if callable(compile_capabilities):
            descriptor_capabilities = compile_capabilities(
                seed_tools,
                namespace=namespace,
                fallback_chain=fallback_chain,
                archive=self.archive,
            )
        else:
            descriptor_capabilities = tools_to_capabilities(
                seed_tools,
                namespace=namespace,
                fallback_chain=fallback_chain,
            )
        head_capabilities = [
            cap for cap in session.get("head_capabilities", []) or [] if isinstance(cap, dict)
        ]
        workflow_capabilities = self._verified_workflow_capabilities(session, domain)
        candidate_capabilities = self._dedupe_capabilities(
            [*workflow_capabilities, *head_capabilities, *(descriptor_capabilities or [])]
        )
        registry, registry_events = self._install_session_registry(
            session,
            namespace,
            candidate_capabilities,
            seed_tools,
        )
        capabilities = [
            capability
            for capability in candidate_capabilities
            if self._registry_contains_capability(registry, capability)
        ]
        raw_goal = str(session.get("goal") or "").strip()
        planner_goal = (
            None
            if raw_goal.lower()
            in {"", "explore", "compile capabilities", "probe capabilities"}
            else raw_goal
        )
        execution_plan = plan_execution(
            registry,
            planner_goal,
            allowed_origins=session.get("allowed_origins") or None,
            mutation_policy=self.mutation_policy,
        )
        route_plan = self._legacy_route_plan_from_execution_plan(
            registry,
            capabilities,
            execution_plan,
        )

        # Publish to the live runtime first. Until that succeeds, the previous
        # session generation remains the sole listing/execution authority.
        runtime = session.get("runtime")
        replace_registry = getattr(runtime, "replace_registry", None)
        if callable(replace_registry):
            replace_registry(registry.public_payload())

        session["capability_registry"] = registry
        session["capabilities"] = capabilities
        # Regenerated projection only -- never read back as a seed. This is
        # the sole write site for session["jit_tools"].
        #
        # ...and the projection is rebuilt from `registry.list_descriptors()`,
        # which knows nothing about the goal, so Head 4's goal ranking was
        # discarded here on every mount. MEASURED: the tool the goal NAMES
        # ranked into position 0 by H4 reached the driver at position 30 of 55,
        # behind ~35 footer links. Re-order the projection (never the registry:
        # it stays the sole resolution/execution authority).
        session["jit_tools"] = self._rank_tools_for_goal(
            to_jit_tools(registry), session.get("goal")
        )
        session["execution_plan"] = execution_plan
        self._index_session_capabilities(session)
        session["route_plan"] = route_plan
        if registry_events:
            session.setdefault("events", []).extend(registry_events)
        try:
            self._rotate_drifted_capability_ids(domain, capabilities)
        except Exception as exc:
            session.setdefault("events", []).append(
                {
                    "source": "H8",
                    "event": "capability_id_rotation_failed",
                    "reason": exc.__class__.__name__,
                }
            )
        self._persist_capability_drift_fingerprints(domain, capabilities)
        return capabilities

    @staticmethod
    def _legacy_route_plan_from_execution_plan(
        registry: CapabilityRegistry,
        capabilities: List[Dict[str, Any]],
        execution_plan: ExecutionPlan,
    ) -> Dict[str, Any]:
        by_canonical_id: Dict[str, Dict[str, Any]] = {}
        for capability in capabilities:
            for key in ("id", "name", "tool_name"):
                value = capability.get(key)
                entry = registry.get(str(value)) if value else None
                if entry is not None:
                    by_canonical_id[entry.descriptor.capability_id] = capability
                    break

        ordered_ids = [
            route.capability_id for route in execution_plan.ordered_routes
        ]
        ordered_ids.extend(
            rejection.route.capability_id
            for rejection in execution_plan.rejections
            if rejection.route.capability_id not in ordered_ids
        )
        ordered = [
            by_canonical_id[capability_id]
            for capability_id in ordered_ids
            if capability_id in by_canonical_id
        ]
        primary = execution_plan.primary
        return {
            "route": (
                by_canonical_id.get(primary.capability_id)
                if primary is not None
                else None
            ),
            "ordered_capabilities": ordered,
            "fallback_reasons": [
                {
                    "capability_id": (
                        by_canonical_id.get(rejection.route.capability_id, {}).get("id")
                        or rejection.route.capability_id
                    ),
                    "reason": rejection.reason.value,
                }
                for rejection in execution_plan.rejections
            ],
            "execution_plan": execution_plan.to_dict(),
        }

    @staticmethod
    def _legacy_tool_from_capability(
        capability: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        return legacy_tool_from_capability(capability)

    def _install_session_registry(
        self,
        session: Dict[str, Any],
        namespace: str,
        capabilities: List[Dict[str, Any]],
        seed_tools: List[Dict[str, Any]],
    ) -> Tuple[CapabilityRegistry, List[Dict[str, Any]]]:
        target = str(session.get("target") or "")
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme and parsed.hostname:
            port = f":{parsed.port}" if parsed.port is not None else ""
            origin = f"{parsed.scheme}://{parsed.hostname}{port}"
        else:
            origin = "https://legacy.invalid"

        candidate_tools: List[Dict[str, Any]] = [
            tool for tool in seed_tools if isinstance(tool, dict)
        ]
        existing_names = {
            str(tool.get("name") or "") for tool in candidate_tools
        }
        for capability in capabilities:
            tool = self._legacy_tool_from_capability(capability)
            if tool is None or str(tool.get("name") or "") in existing_names:
                continue
            candidate_tools.append(tool)
            existing_names.add(str(tool.get("name") or ""))

        entries: List[ExecutableCapability] = []
        registry_events: List[Dict[str, Any]] = []
        workflow_tools: List[Dict[str, Any]] = []
        for tool in candidate_tools:
            raw_meta = tool.get("meta")
            tool_meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
            if tool_meta.get("action") == "verified_workflow":
                workflow_tools.append(tool)
                continue
            try:
                entries.append(
                    executable_from_legacy_tool(
                        tool,
                        namespace=namespace,
                        origin=origin,
                    )
                )
            except (TypeError, ValueError) as exc:
                registry_events.append(
                    {
                        "source": "registry",
                        "event": "legacy_capability_rejected",
                        "tool_name": str(tool.get("name") or ""),
                        "reason": exc.__class__.__name__,
                    }
                )

        # Two genuinely-distinct discovered operations can collapse to one
        # registry slot: the semantic fingerprint (hence capability_id) is
        # selector/query/value-free, and a binding_key keys only on the
        # endpoint operation -- so the same endpoint rediscovered via two
        # surfaces, or a query-only variant of a path the fingerprint strips,
        # collide. ``CapabilityRegistry.build`` rejects the WHOLE generation
        # with RegistryConflict on the first such collision, so a real
        # multi-surface API would make compile() register zero capabilities.
        # H4's endpoint dedup already ranks + records these alternates as
        # ordered fallback_ids; here we make the raw-seed path idempotent with
        # it by collapsing collisions to the first occurrence (with a trace
        # event) BEFORE build, preserving build()'s one-entry-per-fingerprint
        # invariant instead of aborting.
        entries, dedupe_events = self._dedupe_registry_entries(entries)
        registry_events.extend(dedupe_events)

        # Workflows are compiled only after their dependencies. Each step is
        # pinned to the dependency's current semantic fingerprint, preventing
        # an H8 trace from silently replaying against changed behavior.
        dependency_registry = CapabilityRegistry.build(entries)
        domain = self._domain_from_target(target)
        for tool in workflow_tools:
            try:
                raw_meta = tool.get("meta")
                tool_meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
                raw_steps = tool_meta.get("steps")
                rewritten_steps: List[Dict[str, Any]] = []
                if isinstance(raw_steps, list):
                    for raw_step in raw_steps:
                        if not isinstance(raw_step, dict):
                            continue
                        rewritten = dict(raw_step)
                        stale_id = str(rewritten.get("capability_id") or "")
                        current_id = self.archive.current_capability_id(domain, stale_id)
                        dependency = (
                            dependency_registry.get(current_id)
                            or dependency_registry.get(stale_id)
                        )
                        if dependency is None:
                            raise ValueError(
                                f"workflow dependency {stale_id!r} is not registered"
                            )
                        rewritten["capability_id"] = dependency.descriptor.capability_id
                        rewritten["semantic_fingerprint"] = (
                            dependency.descriptor.semantic_fingerprint
                        )
                        rewritten_steps.append(rewritten)
                tool_meta["steps"] = rewritten_steps
                entries.append(
                    executable_from_legacy_tool(
                        {**tool, "meta": tool_meta},
                        namespace=namespace,
                        origin=origin,
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                registry_events.append(
                    {
                        "source": "registry",
                        "event": "legacy_capability_rejected",
                        "tool_name": str(tool.get("name") or ""),
                        "reason": exc.__class__.__name__,
                    }
                )
        # Re-run the collision collapse now that workflow entries have been
        # appended (a workflow can share a binding/fingerprint too); the
        # already-deduped non-workflow entries are unique, so this only guards
        # the freshly-appended workflow entries.
        entries, dedupe_events = self._dedupe_registry_entries(entries)
        registry_events.extend(dedupe_events)
        return CapabilityRegistry.build(entries), registry_events

    @staticmethod
    def _dedupe_registry_entries(
        entries: List[ExecutableCapability],
    ) -> Tuple[List[ExecutableCapability], List[Dict[str, Any]]]:
        """Collapse entries that would collide inside ``CapabilityRegistry.build``.

        ``build`` raises ``RegistryConflict`` on the first duplicate
        ``capability_id``, executable ``binding_key``, OR ``name`` and discards
        the whole generation. Keep the first occurrence and demote each
        subsequent collision with a ``duplicate_capability_collapsed`` trace
        event -- mirroring the ordered-fallback record H4's endpoint dedup
        already emits -- so a real multi-surface API registers its canonical
        capabilities instead of returning zero. This runs BEFORE ``build``,
        so build()'s one-entry-per-fingerprint invariant is untouched.

        The NAME collapse is the GL-2 fix: two genuinely-distinct discovered
        operations that happen to share a display name (e.g. two surfaces both
        surfaced as ``direct_fetch_data`` -- observed live on the Wikipedia
        mount) have different ids/bindings, so the id/binding checks let both
        through, and build() then aborts the whole mount on the duplicate name.
        Collapsing same-name entries to the first keeps the mount alive and
        makes registry REBUILDS (recompile_page / refresh_schemas) safe too.
        """
        deduped: List[ExecutableCapability] = []
        events: List[Dict[str, Any]] = []
        seen_ids: set = set()
        seen_bindings: set = set()
        seen_names: set = set()
        for entry in entries:
            descriptor = entry.descriptor
            capability_id = descriptor.capability_id
            binding_key = _binding_key(entry.binding)
            if (
                capability_id in seen_ids
                or binding_key in seen_bindings
                or descriptor.name in seen_names
            ):
                events.append(
                    {
                        "source": "registry",
                        "event": "duplicate_capability_collapsed",
                        "tool_name": descriptor.name,
                        "capability_id": capability_id,
                    }
                )
                continue
            seen_ids.add(capability_id)
            seen_bindings.add(binding_key)
            seen_names.add(descriptor.name)
            deduped.append(entry)
        return deduped, events

    @staticmethod
    def _registry_contains_capability(
        registry: CapabilityRegistry,
        capability: Dict[str, Any],
    ) -> bool:
        """Return whether a public legacy capability has one executable binding."""
        for key in ("id", "name", "tool_name"):
            value = capability.get(key)
            if value and registry.get(str(value)) is not None:
                return True
        return False

    @classmethod
    def _dedupe_capabilities(cls, capabilities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        deduped: List[Dict[str, Any]] = []
        seen: set = set()
        for capability in capabilities or []:
            if not isinstance(capability, dict):
                continue
            key = cls._capability_dedupe_key(capability)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(capability)
        return deduped

    @staticmethod
    def _capability_dedupe_key(capability: Dict[str, Any]) -> Tuple[Any, ...]:
        meta = capability.get("meta") if isinstance(capability.get("meta"), dict) else {}
        identity = meta.get("identity") if isinstance(meta, dict) else None
        if isinstance(identity, dict):
            try:
                encoded = json.dumps(identity, sort_keys=True, default=str)
            except TypeError:
                encoded = repr(sorted(identity.items()))
            return ("identity", capability.get("source_type"), encoded)
        cap_id = capability.get("id")
        if cap_id:
            return ("id", str(cap_id))
        return (
            "tool",
            str(capability.get("source_type") or ""),
            str(capability.get("tool_name") or capability.get("name") or ""),
        )

    @staticmethod
    def _resolve_capability_tool_name(session: Dict[str, Any], requested: str) -> str:
        # Only a NAME match short-circuits: matching by id/alias here would
        # wrongly return a bare capability_id unchanged instead of letting it
        # fall through to the id->tool_name index below.
        registry = session.get("capability_registry")
        if isinstance(registry, CapabilityRegistry):
            entry = registry.get(requested)
            if entry is not None and entry.descriptor.name == requested:
                return requested
        index = session.get("capability_index") or {}
        if requested in index:
            return str(index[requested])
        for capability in session.get("capabilities", []):
            if requested in {
                capability.get("id"),
                capability.get("name"),
                capability.get("tool_name"),
            }:
                return str(capability.get("tool_name"))
        return requested

    def _resolve_capability_tool_name_via_h8_id_map(
        self,
        session: Dict[str, Any],
        domain: str,
        requested: str,
    ) -> str:
        """Resolve *requested* to a live tool name, retrying through H8's
        id-rotation map when the direct lookup finds nothing.

        A caller may hold a capability id minted on a previous mount that
        has since drifted/rotated (H8 §7-C Task 5). Before that lookup is
        allowed to fail, consult ``archive.current_capability_id`` and, if
        it resolves to a different id, retry the direct lookup with it.
        Guarded end-to-end: a missing/None archive or lookup error never
        breaks the normal resolution path.
        """
        resolved = self._resolve_capability_tool_name(session, requested)
        if resolved != requested:
            return resolved
        current_capability_id = getattr(self.archive, "current_capability_id", None)
        if not callable(current_capability_id):
            return resolved
        try:
            mapped_id = current_capability_id(domain, requested)
        except Exception:
            return resolved
        if not mapped_id or mapped_id == requested:
            return resolved
        return self._resolve_capability_tool_name(session, mapped_id)

    @staticmethod
    def _session_resource_names(session_id: str) -> List[str]:
        return [
            f"hydra://sessions/{session_id}",
            f"hydra://sessions/{session_id}/capabilities",
            f"hydra://sessions/{session_id}/tools",
        ]

    def _probe_budget(self) -> ProbeBudget:
        return ProbeBudget(
            seconds=float(getattr(self.config, "probe_default_budget_seconds", 30)),
            max_actions=int(getattr(self.config, "probe_default_budget_actions", 20)),
            max_requests=int(getattr(self.config, "probe_default_max_requests", 200)),
            stop_on_structured_match=bool(
                getattr(self.config, "probe_stop_on_structured_match", True)
            ),
            min_structured_caps_to_skip=int(
                getattr(self.config, "probe_min_structured_caps_to_skip", 3)
            ),
        )

    def _mount_auto_probe_should_run(
        self,
        capabilities: List[Dict[str, Any]],
        route_plan: Dict[str, Any],
    ) -> bool:
        direct_count = len(self._direct_probe_capabilities(capabilities))
        min_caps = int(getattr(self.config, "probe_min_structured_caps_to_skip", 3))
        route = route_plan.get("route") if isinstance(route_plan, dict) else None
        route_direct = (
            isinstance(route, dict)
            and route in self._direct_probe_capabilities([route])
        )
        return direct_count < min_caps or not route_direct

    def _run_probe_loop_for_session(
        self,
        target: str,
        session: Dict[str, Any],
        budget: ProbeBudget,
        *,
        cancel_event: Optional["threading.Event"] = None,
    ) -> "ProbeResult":
        """Drive the real Task 8 observe->promote->verify->stop loop for a
        mounted session, wired to this SDK's shared H6/H7/verifier/executor
        instances.

        This is the sole call site ``mount(probe=...)`` and ``probe()``
        should use in place of a bare ``probe_site(...)`` decision: unlike
        ``probe_site``, ``run_probe_loop`` degrades safely to the exact same
        no-browser decision when a sufficient structured route already
        exists (or a hard-stop condition already applies) -- it only ever
        touches the browser when there is real probing work to do.
        """

        if session.get("page") is None:
            enclave = session.get("enclave")
            page = getattr(enclave, "page", None) if enclave is not None else None
            if page is not None:
                session["page"] = page
        session.setdefault("challenge_router", self.router)
        # ``cancel_event`` is accepted both as an explicit kwarg (for direct
        # callers) and via ``session["_probe_cancel_event"]`` -- the latter is
        # what ``_run_probe_loop_bounded`` actually uses, so a test double
        # that replaces this method with a plain ``(target, session,
        # budget)``-shaped callable (see tests/probe/test_probe_wiring.py)
        # keeps working unchanged.
        resolved_cancel_event = cancel_event or session.get("_probe_cancel_event")
        return run_probe_loop(
            target,
            session,
            budget,
            verifier=self.compiled_capability_verifier,
            executor=self.executor,
            cancel_event=resolved_cancel_event,
        )

    async def _run_probe_loop_bounded(
        self,
        target: str,
        session: Dict[str, Any],
        budget: ProbeBudget,
    ) -> "ProbeResult":
        """Run the synchronous probe loop under a hard wall-clock deadline.

        The probe is strictly best-effort enrichment: ``mount``/``probe`` have
        already compiled and populated the session ``CapabilityRegistry`` and
        mounted tool list BEFORE this runs. The loop only checks its stop
        conditions *between* actions, and it drives the async browser page from
        sync code via ``verifier._run_maybe_async`` (a helper-thread
        ``asyncio.run`` whose ``thread.join`` carries no timeout). A single
        browser action that never returns -- e.g. a ``page.goto`` /
        ``networkidle`` wait, or a Playwright call driven off the page's own
        event loop -- would otherwise stall ``mount`` forever.

        We run the loop in a **daemon** thread and await its completion via a
        thread-safe ``asyncio.Event`` with ``asyncio.wait_for``. A daemon
        thread + Event (rather than ``asyncio.to_thread``) is deliberate:
        ``wait_for`` over ``to_thread`` cannot cancel an uncancellable worker
        and would block awaiting it, and a non-daemon pool thread would wedge
        interpreter/executor shutdown. On timeout (or any probe error) we set
        a thread-safe ``cancel_event`` the worker's ``run_probe_loop`` checks
        at the top of every iteration (so it stops instead of mutating the
        session further), then await one additional BOUNDED grace period for
        the worker to actually finish and join. If it still has not joined
        after that grace period we log a hard "did not join" condition and
        abandon the (daemon, non-blocking-on-exit) worker rather than
        silently pretending it stopped.
        """
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        box: Dict[str, Any] = {}
        cancel_event = threading.Event()
        if isinstance(session, dict):
            session["_probe_cancel_event"] = cancel_event

        def _worker() -> None:
            try:
                box["result"] = self._run_probe_loop_for_session(
                    target, session, budget
                )
            except BaseException as exc:  # noqa: BLE001 - surfaced as degradation
                box["error"] = exc
            finally:
                loop.call_soon_threadsafe(done.set)

        thread = threading.Thread(target=_worker, name="hydra-probe", daemon=True)
        thread.start()
        try:
            await asyncio.wait_for(
                done.wait(), timeout=max(0.0, float(budget.seconds))
            )
        except asyncio.TimeoutError:
            cancel_event.set()
            grace_seconds = max(
                0.0, float(getattr(self.config, "probe_cancel_grace_seconds", 2.0))
            )
            try:
                await asyncio.wait_for(done.wait(), timeout=grace_seconds)
            except asyncio.TimeoutError:
                pass
            # The grace period IS the ``asyncio.wait_for`` above -- a plain,
            # near-zero ``join`` here only closes the tiny race between
            # ``done.set()`` (called via ``call_soon_threadsafe`` from the
            # worker's ``finally``) and the OS actually marking the thread
            # object not-alive; it must never add a SECOND full grace wait.
            thread.join(timeout=0.05)
            if thread.is_alive():
                logger.error(
                    "SDK: probe worker did not join within the %.1fs "
                    "cancellation grace period after the time budget "
                    "expired; abandoning the daemon worker (it cannot block "
                    "process exit). Any late mutation it attempts is refused "
                    "by the probe loop's own cancellation check.",
                    grace_seconds,
                )
            # A sealed session marker: even if the worker is still alive and
            # somehow re-enters a mutation path, this is the auxiliary
            # signal (alongside cancel_event, already checked inside
            # run_probe_loop's own iteration guard) that the session is
            # closed to further probe mutation.
            if isinstance(session, dict):
                session["_probe_cancelled"] = True
            return self._probe_degraded_result(
                target, session, budget, "time_budget_exhausted"
            )
        if "error" in box:
            logger.warning(
                "SDK: probe loop degraded (best-effort enrichment): %s",
                box["error"],
            )
            return self._probe_degraded_result(
                target, session, budget, "probe_error"
            )
        return box["result"]

    async def _finish_probe_lifecycle(
        self,
        session_id: str,
        session: Dict[str, Any],
    ) -> None:
        """Return a completed probe pass to READY without hiding challenges."""
        runtime = session.get("runtime") if isinstance(session, dict) else None
        if runtime is None or runtime.snapshot().state is not LifecycleState.PROBING:
            return
        await self.kernel.apply_event(session_id, LifecycleEvent.READY)

    def _probe_degraded_result(
        self,
        target: str,
        session: Dict[str, Any],
        budget: ProbeBudget,
        stop_reason: str,
    ) -> "ProbeResult":
        """A browser-free, promote-nothing ProbeResult (probe='off' equivalent)."""
        no_op = probe_site(target, session, budget)
        no_op.should_continue_browser = False
        no_op.stop_reason = stop_reason
        no_op.trace = []
        return no_op

    def _promote_probe_capabilities_into_registry(
        self,
        session_id: str,
        probe_decision: "ProbeResult",
    ) -> None:
        """Fold verified probe-promoted direct capabilities into the
        session's live ``CapabilityRegistry`` so ``call_tool``/``execute``/
        ``run`` can resolve and execute them immediately -- and so H8
        persistence (``_persist_session`` / ``save_profile``) carries them
        into the next mount of this domain.

        ``run_probe_loop`` already appends promoted capability dicts
        directly onto ``session["capabilities"]`` for display/route-plan
        purposes, but that list is a pure *projection* rebuilt from
        ``session["head_capabilities"]`` (plus workflow/seed-tool
        candidates) every time ``_sync_session_capabilities`` runs. Without
        this fold-in, the very next sync would silently drop the promoted
        capability. Folding it into ``head_capabilities`` first -- the same
        already-capability-shaped pool H1/H2/H3 use -- means the existing,
        untouched ``legacy_tool_from_capability`` /
        ``executable_from_legacy_tool`` pipeline computes its canonical
        ``capability_id`` the same way every other capability gets one; nothing
        here invents a second identity scheme.
        """

        session = self.kernel.sessions.get(session_id)
        if session is None:
            return
        promoted = [
            capability
            for capability in probe_decision.direct_capabilities
            if isinstance(capability, dict)
            and capability.get("source_type") == "observed_xhr"
            and (capability.get("meta") or {}).get("verifier_status") == "verified"
            and (capability.get("meta") or {}).get("discovered_by") == "probe"
        ]
        if not promoted:
            return
        head_capabilities = [
            capability
            for capability in session.get("head_capabilities", []) or []
            if isinstance(capability, dict)
        ]
        existing_ids = {
            str(capability.get("id") or capability.get("tool_name") or "")
            for capability in head_capabilities
        }
        changed = False
        for capability in promoted:
            capability_key = str(capability.get("id") or capability.get("tool_name") or "")
            if capability_key and capability_key in existing_ids:
                continue
            head_capabilities.append(capability)
            existing_ids.add(capability_key)
            changed = True
        if not changed:
            return
        session["head_capabilities"] = head_capabilities
        self._sync_session_capabilities(session_id)

    def _store_session_probe_memory(
        self,
        session_id: str,
        *,
        direct_capabilities: List[Dict[str, Any]],
        browser_action_capabilities: List[Dict[str, Any]],
        probe_summary: Dict[str, Any],
        probe_result: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        session = self.kernel.sessions.get(session_id)
        if not session:
            return None
        probe_memory = {
            "direct_capabilities": list(direct_capabilities),
            "browser_action_capabilities": list(browser_action_capabilities),
            "probe_summary": dict(probe_summary),
        }
        if isinstance(probe_result, dict):
            probe_memory["probe_result"] = dict(probe_result)
        session["direct_capabilities"] = probe_memory["direct_capabilities"]
        session["browser_action_capabilities"] = probe_memory["browser_action_capabilities"]
        session["probe_summary"] = probe_memory["probe_summary"]
        if isinstance(probe_result, dict):
            session["probe_result"] = probe_memory["probe_result"]
        session["probe_memory"] = probe_memory
        return probe_memory

    def _persist_session_probe_memory(self, session_id: str) -> None:
        session = self.kernel.sessions.get(session_id)
        if not session or not isinstance(session.get("probe_memory"), dict):
            return
        target = str(session.get("target") or "")
        parsed = urllib.parse.urlparse(target)
        domain = parsed.netloc or target
        if not domain:
            return
        sniffer = session.get("sniffer", self._get_session_sniffer(session_id))
        try:
            endpoints = sniffer.get_endpoints() if hasattr(sniffer, "get_endpoints") else []
        except Exception:
            endpoints = []
        self.archive.save_profile(
            domain=domain,
            fingerprint_hash=str(session.get("fingerprint_hash") or ""),
            axtree=session.get("axtree") or {},
            jit_tools=session.get("jit_tools") or [],
            discovered_apis=endpoints,
            capabilities=session.get("capabilities") if isinstance(session.get("capabilities"), list) else None,
            route_plan=session.get("route_plan") if isinstance(session.get("route_plan"), dict) else None,
            probe_memory=session.get("probe_memory"),
        )

    @staticmethod
    def _direct_probe_capabilities(capabilities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        direct_sources = {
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
        return [
            capability
            for capability in capabilities or []
            if isinstance(capability, dict) and str(capability.get("source_type") or "") in direct_sources
        ]

    @staticmethod
    def _browser_action_capabilities(capabilities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        browser_sources = {"browser_dom", "browser_action"}
        browser_side_effects = {"browser_mutation", "capture"}
        browser_capabilities: List[Dict[str, Any]] = []
        for capability in capabilities or []:
            if not isinstance(capability, dict):
                continue
            source_type = str(capability.get("source_type") or "")
            side_effect = str(capability.get("side_effect") or "")
            if source_type in browser_sources or source_type.startswith("browser_"):
                browser_capabilities.append(capability)
            elif side_effect in browser_side_effects or side_effect.startswith("browser_"):
                browser_capabilities.append(capability)
        return browser_capabilities

    @staticmethod
    def _probe_summary(
        *,
        direct_capabilities: List[Dict[str, Any]],
        browser_action_capabilities: List[Dict[str, Any]],
        route_plan: Dict[str, Any],
        browser_launched: bool,
    ) -> Dict[str, Any]:
        structured_source_counts: Dict[str, int] = {}
        for capability in direct_capabilities:
            source_type = str(capability.get("source_type") or "unknown")
            structured_source_counts[source_type] = structured_source_counts.get(source_type, 0) + 1

        route = route_plan.get("route") if isinstance(route_plan, dict) else None
        if not isinstance(route, dict):
            route = {}

        return {
            "direct_capability_count": len(direct_capabilities),
            "browser_action_capability_count": len(browser_action_capabilities),
            "structured_source_counts": structured_source_counts,
            "preferred_route_source_type": route.get("source_type"),
            "preferred_route_tool": route.get("tool_name"),
            "browser_launched": browser_launched,
            "fallback_reason": None if direct_capabilities else "no_direct_capability",
        }

    async def export_dynamic_tools(
        self,
        target: str,
        goal: str = "explore",
        credentials: Optional[Dict[str, str]] = None,
        mode: str = "stealth",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        browserbase_project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        mounted = await self.orchestrator.mount(
            target,
            goal=goal,
            credentials=credentials,
            probe="off",
            mode=mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            browserbase_project_id=browserbase_project_id,
        )
        result = dict(mounted)
        result.setdefault("schema_version", "2.0.0")
        result.setdefault("langchain_tools", None)
        try:
            from .adapters.langchain_tools import get_dynamic_tools

            result["langchain_tools"] = get_dynamic_tools(
                str(result["session_id"]),
                self,
            )
        except Exception as exc:
            logger.info("SDK: LangChain dynamic tools not available (%s).", exc)
        return result

    async def _drive_session_to_ready(self, session_id: str) -> None:
        """Drive a runtime-managed session to ``LifecycleState.READY``.

        Mirrors ``orchestrator._attempt_structured_mount``: from ``CREATED``
        apply ``DISCOVER``, then apply ``READY`` unless the runtime already
        rests there. A legacy plain-dict session (no runtime) is left
        untouched. Invariant 15: every mount entry point surfaces a session
        only once the FSM is ``READY`` — so there is one owner of the READY
        transition, no post-hoc ``EXECUTING``->``READY`` bump.
        """
        session = self.kernel.sessions.get(session_id)
        runtime = session.get("runtime") if session is not None else None
        if not isinstance(runtime, HydraSessionRuntime):
            return
        if runtime.snapshot().state is LifecycleState.CREATED:
            await self.kernel.apply_event(session_id, LifecycleEvent.DISCOVER)
        if runtime.snapshot().state is not LifecycleState.READY:
            await self.kernel.apply_event(session_id, LifecycleEvent.READY)

    async def _export_dynamic_tools_legacy(
        self,
        target: str,
        goal: str = "explore",
        credentials: Optional[Dict[str, str]] = None,
        mode: str = "stealth",
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        browserbase_project_id: Optional[str] = None,
        scout_result: Optional[tuple] = None,
        allow_cache: bool = True,
    ) -> Dict[str, Any]:
        """
        Runs the full pipeline and returns raw JIT tool schemas + LangChain StructuredTool instances.
        Session is kept alive so callers can execute tools. Call close_session() when done.
        """
        session_id = str(uuid.uuid4())
        logger.info(f"SDK: Exporting dynamic tools for {target}")

        parsed = urllib.parse.urlparse(target)
        domain = parsed.netloc or target
        context = HydraExecutionContext(session_id=session_id, target=target, goal=goal)
        context.transition("prepare")

        context.transition("scout")
        # Reuse the scout the orchestrator already ran for the structured-mount
        # attempt instead of re-scouting the same domain (a full second 18s
        # wall-clock probe that finds the same nothing) -- that redundant scout
        # doubled every browser-fallback mount's cold-start on no-API pages.
        if scout_result is not None:
            api_results, cached_profile = scout_result
        else:
            api_results, cached_profile = await self._scout(target, domain)
        if api_results.get("api_found") or api_results.get("fallback_tools"):
            context.mark_head("H1", "api_surface_found")
        elif cached_profile:
            context.mark_head("H1", "profile_cached")
        else:
            context.mark_head("H1", "scanned")
        cached_tools = await self._check_cache(domain, cached_profile) if allow_cache else None
        # A warm direct-fetch entry is a page SNAPSHOT, not a capability (it embeds
        # the page's whole text in meta.app_data). Serving it here takes the
        # browserless branch below and bypasses every freshness/quality check a
        # live fetch runs -- including the SPA-shell check. Live: kayak.co.in
        # cached an un-rendered React shell and kept mounting 1 tool with no
        # browser even AFTER _looks_like_spa was fixed, because this rung answered
        # first. Domain-level API/embedded tools are untouched.
        if cached_tools:
            from .runtime.orchestrator import _drop_warm_direct_fetch

            _kept = _drop_warm_direct_fetch(cached_tools)
            if len(_kept) != len(cached_tools):
                logger.info(
                    "H8: dropped %d stale direct-fetch snapshot(s) for %s; "
                    "re-acquiring live",
                    len(cached_tools) - len(_kept), domain,
                )
            cached_tools = _kept
        if not self._cached_tools_are_usable(cached_tools):
            # A profile carrying no PAGE-DERIVED tools is degenerate: serving it
            # skips _launch() forever, so a domain that once mounted badly can
            # never mount well again. Live: kayak cached a 1-tool browserless
            # profile before the SPA-shell fix and kept returning it afterwards,
            # while the same mount against a fresh archive gave 71 tools and a
            # real browser. Re-mounting costs one mount; serving this costs the
            # domain permanently.
            if cached_tools:
                logger.info(
                    "H8: ignoring a cached profile for %s with no page-derived "
                    "tools -- re-mounting instead of serving a degenerate catalog",
                    domain,
                )
            cached_tools = None

        if cached_tools:
            # A cache hit needs no browser — skip _launch() entirely and create
            # a lightweight session to hold the cached tools. Drive the kernel
            # FSM onto the SAME spine every other mount rides: from CREATED
            # apply DISCOVER, then REST at READY (invariant 15 — surface a
            # session only once the FSM is READY), exactly like
            # orchestrator._attempt_structured_mount.
            session = await self.kernel.create_session(session_id, target, goal, mode, cdp_url=cdp_url, browserbase_api_key=browserbase_api_key)
            await self._drive_session_to_ready(session_id)
            session["_registry_seed_tools"] = cached_tools
            session["camouflage"] = self._camouflage_factory()
            session["execution_context"] = context
            self._hydrate_session_h8_memory(session, domain)
            self._restore_session_capability_memory(session_id, cached_profile)
            context.select_route("cache_hit", reason="cached profile reused without live drift check")
            context.mark_browser_launched(False)
            context.mark_head("H8", "cache_hit", detail="drift_unchecked")
            context.transition("ready")
            self.archive.vector_store.index_tools(domain, cached_tools)
            jit_tools = cached_tools
        else:
            context.select_route("browser_control", reason="dynamic tools export")
            context.transition("launch")
            session, page = await self._launch(
                session_id,
                target,
                goal,
                mode,
                credentials,
                cdp_url,
                browserbase_api_key,
                browserbase_project_id,
                parsed,
                context=context,
            )
            self._hydrate_session_h8_memory(session, domain)
            # _launch() already applied DISCOVER before it navigated (invariant
            # 15); a stubbed _launch (test double) may leave the runtime at
            # CREATED, so ensure DISCOVERING either way. Then compile and REST
            # at READY -- mirroring orchestrator._attempt_structured_mount so
            # every mount entry point (structured, cache-hit, browser) surfaces
            # a session only once the FSM is READY. This is the SINGLE owner of
            # the browser-path READY transition; there is no downstream
            # EXECUTING->READY bump.
            runtime = session.get("runtime")
            if (
                isinstance(runtime, HydraSessionRuntime)
                and runtime.snapshot().state is LifecycleState.CREATED
            ):
                await self.kernel.apply_event(session_id, LifecycleEvent.DISCOVER)
            context.transition("discovering")
            try:
                await self._compile(session_id, domain, api_results)
                context.mark_head("H2", "compiled")
                context.mark_head("H4", "tools_compiled")
                await self._drive_session_to_ready(session_id)
                context.transition("ready")
            except Exception:
                await session["enclave"].close()
                await self.kernel.delete_session(session_id)
                raise
            jit_tools = session.get("jit_tools", [])

        result: Dict[str, Any] = {
            "session_id": session_id,
            "tools": jit_tools,
            "langchain_tools": None,
            "schema_version": "2.0.0",
            "browser_launched": context.browser_launched,
            "execution_context": context.to_metadata(),
        }
        attached_mcp_apps = await self._attach_mcp_app_capabilities(
            session_id, goal=session.get("goal")
        )
        capabilities = session.get("capabilities")
        if isinstance(capabilities, list):
            if attached_mcp_apps:
                capabilities = self._sync_session_capabilities(session_id)
            else:
                self._index_session_capabilities(session)
        else:
            capabilities = self._sync_session_capabilities(session_id)
        route_plan = session.get("route_plan")
        if not isinstance(route_plan, dict):
            route_plan = plan_route(capabilities, goal=goal)
            session["route_plan"] = route_plan
        result["capabilities"] = capabilities
        result["route_plan"] = route_plan
        if isinstance(session.get("h8_memory_summary"), dict):
            result["h8_memory_summary"] = session["h8_memory_summary"]

        try:
            from .adapters.langchain_tools import get_dynamic_tools
            result["langchain_tools"] = get_dynamic_tools(session_id, self)
        except (ImportError, Exception) as e:
            logger.info(f"SDK: LangChain dynamic tools not available ({e}).")

        return result

    async def close_session(self, session_id: str) -> Dict[str, Any]:
        """Closes a session and releases browser resources. Call after export_dynamic_tools."""
        session = self.kernel.sessions.get(session_id)
        context = session.get("execution_context") if session else None
        transfer_artifacts: Optional[Dict[str, Any]] = None

        file_transfer = session.get("file_transfer") if session else None
        transfer_close = (
            getattr(file_transfer, "aclose", None)
            if file_transfer is not None
            else None
        )
        if callable(transfer_close):
            try:
                await asyncio.wait_for(transfer_close(), timeout=15.0)
            except Exception as exc:
                logger.warning(
                    "SDK: close_session() failed to close file transfers "
                    "for session %s: %s",
                    session_id,
                    exc,
                )
        artifacts = (
            getattr(file_transfer, "artifacts", None)
            if file_transfer is not None
            else None
        )
        if callable(artifacts):
            value = artifacts()
            if isinstance(value, dict):
                transfer_artifacts = value

        camouflage = session.get("camouflage") if session else None
        aclose = getattr(camouflage, "aclose", None) if camouflage is not None else None
        if callable(aclose):
            try:
                # Bounded: don't let a hung background peer-verification
                # task delay (or survive) an explicit session close.
                await asyncio.wait_for(aclose(), timeout=10.0)
            except Exception as exc:
                logger.warning(
                    "SDK: close_session() failed to close camouflage tasks "
                    "for session %s: %s", session_id, exc,
                )

        deleted = await self.kernel.delete_session(session_id)
        if context is not None:
            context.mark_terminal(
                kernel_state=SessionState.TEARDOWN,
                session_open=not bool(deleted),
            )

        if not deleted:
            logger.warning(f"SDK: Session {session_id} not found for closing.")
            status = "not_found"
        else:
            logger.info(f"SDK: Session {session_id} closed.")
            status = "closed"

        if self._run_store_initialized and self._run_store is not None:
            try:
                if self._run_store.get_run(session_id) is not None:
                    self._run_store.record_cleanup(
                        run_id=session_id,
                        closed=bool(deleted),
                        orphaned=not bool(deleted),
                    )
            except Exception as exc:  # noqa: BLE001 - teardown must remain best-effort
                logger.warning(
                    "SDK: failed to record durable cleanup (%s).",
                    exc.__class__.__name__,
                )

        result = {
            "session_id": session_id,
            "status": status,
            "execution_context": context.to_metadata() if context is not None else None,
        }
        if transfer_artifacts is not None:
            result["artifacts"] = transfer_artifacts
        return result

    async def navigate(self, session_id: str, url: str) -> Dict[str, Any]:
        return await self.orchestrator.navigate(session_id, url)

    async def _navigate_legacy(self, session_id: str, url: str) -> Dict[str, Any]:
        """Navigates an existing session to a new URL and regenerates JIT tools."""
        session = self.kernel.sessions.get(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")

        page = session["enclave"].page
        parsed = urllib.parse.urlparse(url)
        domain = parsed.netloc or url
        context = session.get("execution_context")
        if context is None:
            context = HydraExecutionContext(
                session_id=session_id,
                target=session.get("target", url),
                goal=session.get("goal", "navigate"),
            )
            session["execution_context"] = context
        context.select_route("browser_control", reason="navigate")
        context.mark_browser_launched(True)
        self._refresh_session_fingerprint_report(session)
        if "camouflage" not in session:
            session["camouflage"] = self._camouflage_factory()
            self._mark_h5_active(session, context)

        await self.kernel.transition_state(session_id, SessionState.DISCOVERING)
        context.transition("discovering")
        full_url = url if parsed.scheme else f"https://{url}"
        logger.info(f"SDK: Navigating session {session_id} to {full_url}")

        # FIX 4: Compliance check — honour robots.txt / rate-limit policy
        # before navigating, matching the pattern used in _launch() and
        # _with_page().  Previously navigate() bypassed this entirely.
        check_fn = getattr(session["enclave"], "check_navigation_allowed", None)
        if check_fn is not None:
            try:
                allowed = await check_fn(full_url)
                if not allowed and self.config.respect_robots:
                    raise PermissionError(
                        f"Navigation to {full_url!r} is disallowed by robots policy."
                    )
            except PermissionError:
                raise
            except Exception as exc:
                logger.warning(
                    "navigate: check_navigation_allowed raised unexpectedly for %s: %s — skipping check",
                    full_url, exc,
                )

        await self._execute_browser_navigation(page, session_id, full_url)

        # The ~18s domain-root sweep is gated by ONE predicate everywhere else
        # (`orchestrator.mount` passes `skip_api_probe=not _scout_worth_attempting`).
        # This path ran it unconditionally, which was affordable when navigate was
        # a rare in-page hop and is not now that a browserless session promotes
        # through it. Same predicate, so the two paths cannot drift.
        from .runtime.orchestrator import RuntimeOrchestrator as _Orchestrator

        if _Orchestrator._scout_worth_attempting(full_url, session.get("goal") or ""):
            # The sweep is ENRICHMENT -- the navigation above already succeeded,
            # so a probe that dies must not retroactively fail it. `scout()`
            # guards only `asyncio.TimeoutError`, and `EgressDenied` is a plain
            # `RuntimeError`: one dead third-party spec url advertised by the
            # page (an unresolvable CDN host is enough) took the whole navigate
            # down. Guarded exactly like its siblings -- `crawl` (line ~4111),
            # `map` (line ~4234) and the orchestrator's REFRESH scout
            # (orchestrator.py ~8004) all already swallow their own sweep --
            # so this was an oversight, not a design. The denial is still named
            # in the log so a policy refusal stays distinguishable from a dead
            # host; what it must not do is silently pass as an ANSWER, and this
            # path returns no answer.
            try:
                api_results = await self.scout.scout(full_url)
            except EgressDenied as exc:
                logger.warning(
                    "navigate: egress policy denied the domain-root sweep of %s "
                    "(%s: %s); the navigation itself succeeded, continuing "
                    "without API enrichment",
                    full_url, exc.decision.reason.value,
                    exc.decision.detail or exc.decision.url,
                )
                api_results = {}
            except Exception as exc:  # noqa: BLE001 - enrichment, never a dependency
                logger.warning(
                    "navigate: domain-root sweep of %s failed (%s); continuing "
                    "without API enrichment", full_url, exc,
                )
                api_results = {}
        else:
            logger.info(
                "navigate: skipping domain-root scout for %s (the mount path "
                "skips it for this target/goal too)", full_url,
            )
            api_results = {}
        if api_results.get("api_found") or api_results.get("fallback_tools"):
            context.mark_head("H1", "api_surface_found")
        else:
            context.mark_head("H1", "scanned")
        await self.kernel.transition_state(session_id, SessionState.INGESTING)
        context.transition("ingesting")
        await self._compile(session_id, domain, api_results)
        context.mark_head("H2", "compiled")
        context.mark_head("H4", "tools_compiled")
        await self.kernel.transition_state(session_id, SessionState.EXECUTING)
        context.transition("executing")

        capabilities = self._sync_session_capabilities(session_id)
        route_plan = session.get("route_plan", {})
        registry = session.get("capability_registry")
        return {
            "session_id": session_id,
            "url": full_url,
            "tools_generated": (
                len(registry) if isinstance(registry, CapabilityRegistry) else 0
            ),
            "capabilities": capabilities,
            "route_plan": route_plan,
            "status": "navigated",
            "browser_launched": True,
            "execution_context": context.to_metadata(),
        }


# Module-level singleton — C1/perf: avoid creating a full SDK stack on every call.
# P1-6: Protected by a threading.Lock for double-checked locking so concurrent
# callers (threads or coroutines that run the init path synchronously) cannot
# construct more than one HydraSDK instance.
_sdk_singleton: Optional[HydraSDK] = None
_sdk_singleton_lock = threading.Lock()


async def execute(
    target: str,
    goal: str,
    credentials: Optional[Dict[str, str]] = None,
    mode: str = "stealth",
    cdp_url: Optional[str] = None,
    browserbase_api_key: Optional[str] = None,
    browserbase_project_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Module-level convenience function. Reuses a singleton SDK to avoid repeated init overhead."""
    global _sdk_singleton
    # Fast path — no lock needed if already initialised
    if _sdk_singleton is None:
        with _sdk_singleton_lock:
            # Double-checked: another thread may have initialised while we waited
            if _sdk_singleton is None:
                _sdk_singleton = HydraSDK()
                await _sdk_singleton.start()
    return await _sdk_singleton.execute(target, goal, credentials, mode, cdp_url, browserbase_api_key, browserbase_project_id)
