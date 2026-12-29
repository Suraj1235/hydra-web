"""Every budget, bound and threshold of the design, in one place.

Why one module: the same number is enforced by several parts (a pause lifetime
by the kernel, the write protocol and the surfaces; a freshness window by the
store and the return pass). A second copy is a second behaviour. Sources are
cited as Appendix B (Tables 77-78, p308-309), §13.6 (Table 32), Table 39,
Table 80 and the sections named. Values marked "ours" fill gaps the document
leaves open.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from .enums import FreshnessClass

KIB: Final = 1024
MIB: Final = 1024 * 1024

# --- Appendix B, Table 77 (carried from the first Hydra) ---------------------
DISCOVERY_BUDGET_S: Final = 18.0
DISCOVERY_PHASES: Final = 4
DISCOVERY_CONCURRENCY: Final = 3
NAVIGATION_TIMEOUT_S: Final = 45.0
FETCH_MAX_BYTES: Final = 32 * MIB
FETCH_TIMEOUT_S: Final = 90.0
FETCH_REQUESTS_PER_SECOND_PER_HOST: Final = 1.0
SPA_TEXT_TO_HTML_RATIO: Final = 0.034
MAX_REDIRECTS: Final = 20
MAX_ADDRESS_ATTEMPTS: Final = 3  # §16.2
WEB_BOT_AUTH_LIFETIME_S: Final = 3600
PAGINATION_DEFAULT_PAGES: Final = 10
PAGINATION_MAX_PAGES: Final = 20
PAGINATION_MAX_BYTES: Final = 8 * MIB
PAGINATION_MAX_S: Final = 60.0
TABLE_WINDOW_CHARS: Final = 12_000
TABLE_DIGEST_CHARS: Final = 6_000
DESCRIPTOR_MAX_BYTES: Final = 256 * KIB
JSON_MAX_DEPTH: Final = 32
JSON_MAX_NODES: Final = 20_000
REGISTRY_MAX_ENTRIES: Final = 1_000
WEBMCP_TOOLS_PER_PAGE: Final = 40
MCP_TOOLS_PER_APP: Final = 6
MCP_DISCOVERY_BOUNDS_S: Final = (25.0, 60.0, 20.0)
WALL_SELF_CLEAR_POLLS: Final = 10
WALL_SELF_CLEAR_INTERVAL_S: Final = 1.0
APPROVAL_LIFETIME_S: Final = 60.0
PAUSE_LIFETIME_S: Final = 3600.0
DUMP_REFUSAL_CHARS: Final = 900
PROFILE_MAX_AGE_DAYS: Final = 7
TRACES_PER_SITE: Final = 500
VERSIONS_PER_DESCRIPTOR: Final = 50
REREAD_PASSES_PER_RUN: Final = 1
REREADS_PER_VALUE: Final = 1
REREAD_MAX_REQUESTS_PER_SITE: Final = 10
REREAD_MAX_S: Final = 20.0

# --- Appendix B, Table 78 (kernel defaults) ----------------------------------
LEASE_TTL_S: Final = 600.0
LEASE_RENEW_S: Final = 60.0
LEASE_SUSPENDED_HOLD_S: Final = 3600.0
LEASE_WAIT_ATTENDED_S: Final = 30 * 60.0
LEASE_WAIT_UNATTENDED_S: Final = 6 * 3600.0
LEASE_PASSED_OVER_LIMIT: Final = 3
AGENT_REQUESTS_PER_S: Final = 1.0
RATE_LIMIT_HALVING_S: Final = 600.0
PERSON_PAGE_LOADS_PER_S: Final = 2.0
PERSON_REQUESTS_PER_S: Final = 4.0
PERSON_BURST: Final = 8
PERSON_RATE_PERCENTILE: Final = 95
PERSON_RATE_WINDOW_DAYS: Final = 7
RATE_RETRY_DEFAULT_S: Final = 60.0
RATE_RETRY_FACTOR: Final = 2.0
RATE_RETRY_TRIES: Final = 3
RATE_SILENT_WAIT_ATTENDED_S: Final = 5 * 60.0
RATE_SILENT_WAIT_UNATTENDED_S: Final = 3600.0
BROWSER_CONTEXTS_DESKTOP: Final = 4  # with at least 8 GB free
BROWSER_CONTEXTS_DESKTOP_MIN_FREE_GB: Final = 8
BROWSER_MB_PER_CONTEXT: Final = 600  # below 8 GB free: one per 600 MB
BROWSER_CONTEXTS_HOME_NODE: Final = 6
BROWSER_CONTEXTS_PHONE_FOREGROUND: Final = 1
BROWSER_CONTEXTS_PHONE_BACKGROUND: Final = 1
PHONE_BACKGROUND_MIN_BATTERY: Final = 0.30
MODEL_CALLS_AT_ONCE_PER_ADDRESS: Final = 4
REAPER_INTERVAL_S: Final = 30.0
REAPER_UNLEASED_CLOSE_S: Final = 60.0
REAPER_UNLEASED_MAX_S: Final = 90.0
ALIAS_LIFETIME_DAYS: Final = 90
STORE_ROW_RETENTION_MONTHS: Final = 24
L0_CROP_PADDING_PX: Final = 16
L0_CROP_MAX_SIDE_PX: Final = 1024
PRUNE_MIN_INTERVAL_S: Final = 3600.0

# --- §13.6 run budgets (Table 32) and §13.3 / §13.5 --------------------------
REPAIR_CALLS_PER_SITE_PER_NODE: Final = 4
CHOOSE_CALLS_PER_STEP: Final = 1
NODE_WALL_S: Final = 600.0
PLAN_CALLS_PER_NODE: Final = 1
PLAN_RETRIES_PER_NODE: Final = 1
EXPLORE_WALL_S: Final = 60.0
SETTLE_BUDGET_S: Final = 3.0
SETTLE_STABLE_FRAMES: Final = 2  # §14.2: no mutation for two frames
WALL_HANDLING_S: Final = 30.0
PAUSE_WAIT_S: Final = PAUSE_LIFETIME_S
PARALLEL_READS_PER_SITE: Final = 3
STEP_TIMEOUT_S: Final = 60.0
LOOP_CHOOSER_MS: Final = 100
STALL_STEPS_WITHOUT_CHANGE: Final = 3
STALL_REPEATED_ACTIONS: Final = 2
STALL_DEFERRALS_IN_A_ROW: Final = 3
EXPECTATION_CHECK_MS: Final = 5  # exact postconditions, no model

# --- Explore budgets (Table 39, §15.1) ---------------------------------------
EXPLORE_MAX_PAGES: Final = 12
EXPLORE_MAX_DEPTH: Final = 3
EXPLORE_REQUESTS_PER_S: Final = 1.0
EXPLORE_MAX_CAPTURED_REQUESTS: Final = 200
EXPLORE_MAX_MODEL_CALLS: Final = 1
EXPLORE_BACKGROUND_S: Final = 30.0

# --- Reads and tables (§14.6, §14.8) -----------------------------------------
SCROLL_MAX_ROUNDS: Final = 40
SCROLL_MAX_S: Final = 45.0
TABLES_PER_PAGE: Final = 50
ROWS_PER_TABLE: Final = 20_000
DIGEST_EDGE_ROWS: Final = 5
DIGEST_MATCHING_ROWS: Final = 8
WALL_VISIBLE_TEXT_FLOOR: Final = 1_200

# --- Matching and drift (§11.5, §14.4, §15.4) --------------------------------
MATCH_WEIGHT_NAME: Final = 0.55
MATCH_WEIGHT_TARGET: Final = 0.25
MATCH_WEIGHT_CONTEXT: Final = 0.20
BIND_SCORE_READ: Final = 0.62
BIND_MARGIN_READ: Final = 0.08
BIND_SCORE_WRITE: Final = 0.75
BIND_MARGIN_WRITE: Final = 0.12
DRIFT_HEALTHY_BELOW: Final = 0.15
DRIFT_BROKEN_AT: Final = 0.35

# --- Health (§15.4.5) --------------------------------------------------------
HEALTH_KEEP: Final = 0.8
HEALTH_GAIN: Final = 0.2
HEALTH_INITIAL: Final = 0.8
HEALTH_OFFERED: Final = 0.8
HEALTH_DEMOTE_BELOW: Final = 0.6
HEALTH_DEMOTE_STREAK: Final = 3
RETIRE_REJECTED_REPAIRS: Final = 5
RETIRE_UNVALIDATED_DAYS: Final = 30
IMPORT_HEALTH_TRUSTED_SIGNER: Final = 0.8
IMPORT_HEALTH_UNKNOWN_SIGNER: Final = 0.5

# --- Decision layer (§13.5, §15.1.8) -----------------------------------------
SHORTLIST_SIZE: Final = 20
SHORTLIST_WIDENED: Final = 60
NO_CALL_PRECISION: Final = 0.99

# --- Recovery ladder bounds (§14.10.1) ---------------------------------------
OBSTRUCTION_CLOSES_PER_OVERLAY: Final = 2
WRONG_STATE_REENTRIES_PER_STATE: Final = 1
REJECTION_REFILLS_PER_FIELD: Final = 1
UNKNOWN_FAILURE_MODEL_CALLS: Final = 1
GOAL_UNMET_ALTERNATIVE_SITES: Final = 1

# --- Freshness windows in seconds (Table 80, §15.8) --------------------------
FRESHNESS_WINDOWS_S: Final[Mapping[FreshnessClass, float]] = MappingProxyType({
    FreshnessClass.LIVE_INVENTORY: 60.0,
    FreshnessClass.PRICE: 15 * 60.0,
    FreshnessClass.BALANCE_STATUS: 3600.0,
    FreshnessClass.SCHEDULE: 86_400.0,
    FreshnessClass.SLOW_RECORD: 86_400.0,
    FreshnessClass.RARE_RECORD: 30 * 86_400.0,
    FreshnessClass.WRITE_BOUND: 0.0,  # always revalidated
})

# --- Decision and latency targets (§13.5.4, §13.7; reported, not enforced) ----
DECISION_TIER1_MS: Final = 5
DECISION_TIER2_MS: Final = 200
PHONE_DECISION_P50_MS: Final = 150
PHONE_DECISION_P95_MS: Final = 500
FIRST_STEP_SHOWN_S: Final = 1.5
FIRST_VISIT_LOOKUP_LIMIT_S: Final = 90.0

# --- Ours: bounds the document implies but does not number -------------------
PLAN_MAX_OPS: Final = 200  # a plan is small; a larger one is a model failure
PLAN_MAX_NESTING: Final = 8
FOREACH_MAX_ITERATIONS: Final = 100
REGEX_PATTERN_MAX_CHARS: Final = 512  # schema "pattern" length bound (ReDoS)
SCHEMA_REF_MAX_CHAIN: Final = 32
