import os
import random
import logging
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional, List, Dict, Tuple
import tempfile

import platformdirs

logger = logging.getLogger("hydra_aci.config")


def default_data_dir() -> Path:
    """Return the platform-appropriate per-user data directory for Hydra ACI.

    Uses ``platformdirs.user_data_dir`` (e.g. ``%LOCALAPPDATA%\\hydra-aci`` on
    Windows, ``~/.local/share/hydra-aci`` on Linux, ``~/Library/Application
    Support/hydra-aci`` on macOS) instead of the current working directory, so
    a real user running Hydra from an arbitrary CWD does not get a stray
    ``hydra_archive.db`` dropped into whatever directory they happened to be
    in. Callers may still override the resulting path via the
    ``HYDRA_ARCHIVE_DB`` env var or an explicit ``archive_db_path`` constructor
    argument.
    """
    return Path(platformdirs.user_data_dir("hydra-aci", appauthor=False))


def default_archive_path() -> Path:
    """Return the default archive DB path inside :func:`default_data_dir`."""
    return default_data_dir() / "archive.db"


def default_settings_path() -> Path:
    """Return the persisted user-settings file inside :func:`default_data_dir`.

    ``hydra-setup`` writes operator choices here (e.g. the opt-in stealth mode)
    so they persist across runs without an env var. Env vars still override the
    file, and the file is absent until the user runs setup.
    """
    override = os.environ.get("HYDRA_SETTINGS_FILE")
    if override:
        return Path(override)
    return default_data_dir() / "settings.json"


@lru_cache(maxsize=1)
def _packaged_doctrine_text() -> str:
    """Read the packaged operator doctrine (cached; empty string if absent).

    Mirrors :func:`hydra_aci.runtime.upstreams`'s asset lookup: the file lives
    beside this package at ``hydra_aci/assets/doctrine.md``. Missing file is
    non-fatal -- the driver just runs without doctrine rather than crashing.
    """
    try:
        path = Path(__file__).resolve().parent / "assets" / "doctrine.md"
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def load_doctrine_text() -> str:
    """Return the operator doctrine spliced into the driver prompt.

    ``HYDRA_DOCTRINE_FILE`` overrides the packaged asset (read FRESH each call so
    an operator/test can swap it without the cache defeating the override); the
    packaged default is cached (``_packaged_doctrine_text``) so there is no
    per-turn disk read on the hot path.
    """
    override = os.environ.get("HYDRA_DOCTRINE_FILE")
    if override:
        try:
            return Path(override).read_text(encoding="utf-8")
        except OSError:
            pass
    return _packaged_doctrine_text()


def load_persisted_settings() -> dict:
    """Best-effort load of the persisted settings file (empty dict on miss)."""
    import json as _json
    try:
        path = default_settings_path()
        if path.exists():
            data = _json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _write_settings_atomic(path: Path, text: str) -> None:
    """Write *text* to *path* atomically (temp file + os.replace).

    Mirrors :func:`hydra_aci.harness._write_text_atomic` (duplicated locally
    rather than imported, to avoid a harness.py <-> config.py import cycle).
    On any exception, the pre-existing file at *path* is left byte-for-byte
    untouched -- a mid-write crash can never truncate/corrupt it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
        text=True,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temp_path, path)
    except Exception:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def save_persisted_settings(updates: dict) -> Path:
    """Merge *updates* into the persisted settings file and return its path.

    The write is atomic (build the merged dict in memory, write to a temp
    file, then ``os.replace`` it into place) so a failed/interrupted write
    can never leave a truncated or partially-written settings.json behind --
    the prior on-disk state is preserved untouched on any error, and the
    error is re-raised to the caller.
    """
    import json as _json
    path = default_settings_path()
    current = load_persisted_settings()
    current.update(updates)
    text = _json.dumps(current, indent=2, sort_keys=True)
    _write_settings_atomic(path, text)
    return path


def configure_stealth(enabled: bool) -> Path:
    """Persist the operator's stealth-mode opt-in (used by ``hydra stealth``)."""
    return save_persisted_settings({"stealth_mode": bool(enabled)})


def configure_dependency_mode(mode: str) -> Path:
    """Persist the operator's DependencyMode opt-in (Task 3A).

    Called ONLY by ``hydra-setup --augmented`` (via
    ``hydra_aci.connect``) -- the sole CLI path that can flip
    ``dependency_mode`` away from the immutable ``"builtin"`` default.
    Mirrors :func:`configure_stealth`'s persisted-setting pattern exactly.
    """
    normalized = str(mode).strip().lower()
    if normalized not in ("builtin", "augmented"):
        raise ValueError(f"dependency_mode must be 'builtin' or 'augmented', got {mode!r}")
    return save_persisted_settings({"dependency_mode": normalized})

# Pools for per-session randomization
_VIEWPORT_POOL = [
    {"width": 1280, "height": 720},
    {"width": 1366, "height": 768},
    {"width": 1440, "height": 900},
    {"width": 1536, "height": 864},
    {"width": 1920, "height": 1080},
    {"width": 1280, "height": 800},
]

# Coherent fingerprint bundles — (user_agent, locale, timezone) tuples
# These are matched sets so UA, locale and timezone are always internally consistent.
_FINGERPRINT_PROFILES: List[Tuple[str, str, str]] = [
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "en-US", "America/New_York"
    ),
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "en-US", "America/Los_Angeles"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "en-GB", "Europe/London"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
        "de-DE", "Europe/Berlin"
    ),
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0",
        "fr-FR", "Europe/Paris"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "ja-JP", "Asia/Tokyo"
    ),
]


@dataclass
class HydraConfig:
    """Centralized configuration for all Hydra components.
    
    All settings can be overridden via environment variables with the HYDRA_ prefix,
    or by passing values directly to the constructor.
    """
    # Paths
    screenshots_dir: Path = field(default_factory=lambda: Path(tempfile.gettempdir()) / "hydra" / "screenshots")
    archive_db_path: Path = field(default_factory=default_archive_path)
    playwright_browsers_path: Optional[Path] = None  # None = use system default

    # Browser defaults (used when randomization is disabled)
    engine: str = "chromium" # "chromium", "firefox", "webkit", or "lightpanda"
    cdp_endpoint: Optional[str] = None # For connecting to external CDP like Lightpanda
    # A PERSISTENT Chrome profile directory. When set, the browser launches with
    # `launch_persistent_context(user_data_dir=...)`, so cookies and logged-in
    # sessions SURVIVE between runs -- sign in once, and every later run is
    # already authenticated.
    #
    # This is the workable form of "just use my normal profile". Chrome >= 136
    # REFUSES DevTools/automation on the default user-data-dir -- it answers
    # "DevTools remote debugging requires a non-default data directory" (verified
    # on Chrome 150) because any local process could otherwise read that profile's
    # cookies. So Hydra keeps its OWN persistent profile instead of borrowing the
    # default one. Env: HYDRA_PROFILE_DIR. Off by default -- an unset value keeps
    # the previous ephemeral-context behaviour byte-for-byte.
    persistent_profile_dir: Optional[str] = None
    # Pluggable browser backend selector.
    # One of: "chromium" (default local Chromium launch), "cdp" (generic CDP
    # remote connect via cdp_endpoint), "lightpanda" (CDP connect via
    # lightpanda_url), "browserbase" (Browserbase cloud session).
    # Env: HYDRA_BROWSER_BACKEND
    browser_backend: str = "chromium"
    # Prefer an installed patched backend for browser work, then degrade to
    # the fully autonomous standard browser path. Explicit backend overrides
    # still win. Env: HYDRA_STEALTH_PREFERRED.
    stealth_preferred: bool = True
    camoufox_disable_coop: bool = False
    # URL for the Lightpanda CDP server (e.g. "ws://localhost:9222").
    # Required when browser_backend == "lightpanda".
    # Env: HYDRA_LIGHTPANDA_URL
    lightpanda_url: Optional[str] = None
    default_user_agent: Optional[str] = None  # None = pick from pool
    # Web Bot Auth (RFC 9421 signatures on the honest identity). The origin that
    # hosts this agent's key directory, e.g. "https://agent.example"; None = off.
    # Env: HYDRA_SIGNATURE_AGENT. The header form: "string" (legacy sf-string,
    # what Cloudflare's verifier documents today) or "dict" (the current draft).
    # Env: HYDRA_SIGNATURE_AGENT_FORMAT.
    signature_agent: Optional[str] = None
    signature_agent_format: str = "string"
    default_viewport: Optional[Dict[str, int]] = None  # None = pick from pool
    default_locale: Optional[str] = None  # None = pick from pool
    default_timezone: Optional[str] = None  # None = pick from pool
    headless: bool = True

    # Session management
    session_ttl_seconds: int = 600  # 10 minutes

    # Security (repr=False so secrets never appear in logs or tracebacks)
    vault_key: Optional[str] = field(default=None, repr=False)
    capsolver_api_key: Optional[str] = field(default=None, repr=False)
    twocaptcha_api_key: Optional[str] = field(default=None, repr=False)
    # Additional captcha-solver providers (Head 7 provider chain). AI-first
    # (CapMonster/CapSolver) -> human (2Captcha/Anti-Captcha) -> free (NopeCHA).
    # repr=False so keys never leak into logs/tracebacks.
    # Env: CAPMONSTER_API_KEY / ANTICAPTCHA_API_KEY / NOPECHA_API_KEY.
    capmonster_api_key: Optional[str] = field(default=None, repr=False)
    anticaptcha_api_key: Optional[str] = field(default=None, repr=False)
    nopecha_api_key: Optional[str] = field(default=None, repr=False)
    # Optional preferred captcha provider name (one of: "capsolver",
    # "capmonster", "anticaptcha", "twocaptcha", "nopecha"). When set and
    # configured, it is tried FIRST; the remaining configured providers still
    # follow the default AI->human->free order as fallbacks.
    # Env: HYDRA_CAPTCHA_PROVIDER.
    captcha_provider: Optional[str] = None
    captcha_provider_timeout: float = 150.0
    captcha_total_timeout: float = 300.0
    captcha_failure_threshold: int = 2
    captcha_cooldown_seconds: float = 30.0

    # Authorized-use gating (P4-3)
    authorized_use: bool = False
    authorized_domains: List[str] = field(default_factory=list)

    # Autonomy policy: which side-effect classes pull a human back into the
    # loop (everything else runs autonomously). Default = only irreversible /
    # high-stakes finalization. Env: HYDRA_AUTONOMY_GATED_EFFECTS (comma list,
    # e.g. "financial,destructive" or, to revert to conservative behavior,
    # "financial,destructive,mutating,idempotent_write,unknown").
    autonomy_gated_side_effects: List[str] = field(
        default_factory=lambda: ["financial", "destructive"]
    )

    # Stealth mode (opt-in, off by default) — an explicit operator choice made
    # once at ``hydra-setup`` and persisted. When enabled: (1) the runtime always
    # prefers a stealth-capable browser backend (camoufox/patchright) + full H5
    # fingerprint camouflage, and (2) challenge/captcha/2FA resolution is
    # AUTO-authorized and auto-engaged whenever needed, with NO per-target
    # prompt — the setup opt-in IS the authorization (informed operator consent
    # for a self-hosted tool the operator owns and is responsible for using
    # lawfully). Independent controls still apply: robots.txt is honored only
    # when ``respect_robots`` is separately ENABLED (it defaults to False -- see
    # the field below and the README, which agree), external solver keys
    # (capsolver/twocaptcha) must be operator-provided for provider-backed
    # captcha solving, and every privileged action is audit-logged.
    stealth_mode: bool = False

    # Task 3A (self-contained non-LLM runtime, plan.md lines 1289-1411): the
    # immutable BUILTIN default. Persisted `dependency_mode` setting
    # (written ONLY by `hydra-setup --augmented`) enables "augmented", then
    # an explicit HYDRA_DEPENDENCY_MODE env var overrides in either
    # direction (highest precedence) -- mirrors stealth_mode's pattern
    # exactly. Merely finding a vendor key (CAPSOLVER_API_KEY etc.) in the
    # environment never changes this. Resolve via
    # hydra_aci.runtime.dependency_mode.resolve_mode(config), not this
    # field directly, for the full precedence chain.
    dependency_mode: str = "builtin"

    # Compliance (P4-1, P4-2)
    #
    # DEFAULT OFF (was True). robots.txt is a convention addressed to CRAWLERS --
    # automated agents that fetch broadly and unattended on their own initiative. A
    # Hydra run is neither: it is a single, user-directed visit to a page the operator
    # asked for, which is what a browser does. No mainstream browser consults
    # robots.txt, and neither browser-use nor Stagehand does, so honouring it here
    # only made Hydra uniquely unable to reach pages its competitors reach -- measured
    # on the live board as a `policy_refusal`, which is a refusal, never a capability.
    #
    # This does NOT touch anything that protects a real boundary: authentication is
    # still required, rate limiting still applies (`rate_limit_rps`), the egress/SSRF
    # policy is unchanged, and privileged actions are still audit-logged. Operators
    # who do want crawler etiquette keep it one flag away, via `respect_robots=True`
    # or HYDRA_RESPECT_ROBOTS=1.
    respect_robots: bool = False
    rate_limit_rps: float = 1.0
    rate_limit_per_domain: bool = True

    # Rendering-proxy fallback (Agent-Reach-style browserless "bypass"): when the
    # direct static fetch is blocked (anti-bot 403) or an SPA shell, route the
    # READ through a reader proxy that renders JS + defeats basic anti-bot and
    # returns markdown -- no browser. `{url}` is substituted with the target.
    # Respects robots by default (see FetchLadder._from_reader_proxy); disable
    # by setting reader_proxy_enabled False.
    reader_proxy_enabled: bool = True
    reader_proxy_url: str = "https://r.jina.ai/{url}"

    # Tunables (P1-5)
    api_timeout: float = 15.0
    api_max_connections: int = 10
    api_max_keepalive: int = 5
    click_delay: float = 0.3
    ws_max_size: int = 8388608   # 8 MiB
    ws_ping_interval: float = 20.0
    #: Browser origins allowed to drive the kernel's JSON-RPC WebSocket.
    #:
    #: EMPTY BY DEFAULT, and that is the security property. Browsers do NOT apply
    #: the Same-Origin Policy to WebSocket handshakes, so any page the operator
    #: merely VISITS can open ws://localhost:8765 -- and loopback binding is no
    #: defence, because the attacker's code runs in the operator's own browser.
    #: MEASURED by execution against a real kernel before this existed:
    #:
    #:     Origin: https://evil.example  ->  EXECUTED  {"sessions": []}
    #:
    #: and `session.init` takes a caller-chosen `cdp_url`, so a hostile page
    #: could point Hydra's browser control at an endpoint it owns.
    #:
    #: A client that sends NO Origin header -- the SDK, the CLI, the test suite,
    #: every non-browser caller -- is always allowed; this list only ever ADDS
    #: browser origins an operator explicitly trusts (a local web UI). Set
    #: HYDRA_WS_ALLOWED_ORIGINS as a comma-separated list to add them.
    #:
    #: ⚠ This is access control, not a capability gate. The product direction is
    #: to never refuse a TASK the operator asked for; deciding WHO may ask is a
    #: different question, and leaving it open is a hole rather than a feature.
    ws_allowed_origins: Tuple[str, ...] = ()

    # Proxy rotation (P3.3): list of proxy URLs e.g. ["http://user:pass@host:port", ...]
    proxy_pool: List[str] = field(default_factory=list)

    # HITL
    hitl_interactive: bool = False  # Default to non-interactive (safe for headless)
    hitl_timeout_seconds: int = 300  # 5 minutes

    # TLS fingerprinting
    tls_ja4_fingerprint: Optional[str] = None
    tls_client_hello_version: int = 772
    tls_cipher_suites: Optional[List[int]] = None

    # Network
    scout_timeout_seconds: int = 5
    #: Simultaneous same-origin requests H1's discovery sweep may have in flight.
    #:
    #: THREE, and a raise to eight was tried and REVERTED. The sweep genuinely
    #: cannot finish its own 29-path list inside the 18s budget at three -- A/B/A
    #: on https://example.com, k=3, probes recorded of 29: 3 -> 26/23/24
    #: (complete 0/3), 8 -> 29/29/29 (3/3) -- so paths at the TAIL of the list,
    #: including `/llms.txt`, are never probed.
    #:
    #: ⛔ BUT RAISING IT IS WORSE. The dedicated allowance for the advertised
    #: phases gives them their own semaphore slots; it cannot give them their own
    #: HOST. Eight blind probes against a slow origin make the spec fetch too slow
    #: to finish, so the high-value phase loses. MEASURED A/B/A/B on
    #: https://petstore3.swagger.io:
    #:
    #:     concurrency 8   refs 1   tools 0      (twice)
    #:     concurrency 3   refs 1   tools 19     (twice)
    #:
    #: The spec was still DISCOVERED at eight and never COMPILED. Trading 19
    #: callable API tools for five extra 404 probes is a capability loss, which
    #: was the stated bound, so the raise is refuted.
    #:
    #: ⚠ THE SWEEP IS THEREFORE MIS-SIZED IN BOTH DIRECTIONS and the real fix is
    #: neither number: shrink or PRIORITISE the 29-path list so the budget cuts
    #: the least valuable guesses instead of whichever started last. That is a
    #: separate unit and is not done.
    scout_max_concurrent: int = 3
    scout_max_retries: int = 1
    # Overall wall-clock budget for H1 discovery. Env: HYDRA_SCOUT_DISCOVERY_BUDGET.
    # Overall wall-clock budget for H1 discovery. Env: HYDRA_SCOUT_DISCOVERY_BUDGET.
    # NOT lowered: a smaller budget risks losing a slow site's discovery, and
    # capability beats ~10s. The real defect is that discovery never FINISHES
    # early -- it burns this whole allowance every time -- which is fixed at the
    # phase level, not by shrinking the bound.
    scout_discovery_budget_seconds: float = 18.0

    # Sniffer
    sniffer_max_calls: int = 1000

    # Autonomous agent loop: max observe->decide->execute steps a single
    # sdk.execute()/run() drives when LLM-driven. Env: HYDRA_AUTONOMOUS_MAX_STEPS.
    autonomous_max_steps: int = 20

    # Per-step wall-clock watchdog for the autonomous agent loop. A single
    # tool call (a browser navigation that never settles, an actionability wait
    # behind an overlay, a huge-DOM evaluate, or a dying browser whose calls
    # HANG instead of raising) must never consume the whole run's budget: on a
    # heavy SPA that one stuck step starves every remaining step and the
    # caller's OUTER wall-clock cancels the run at ZERO recorded steps. Bounding
    # each step converts a pathological hang into a typed, recoverable failed
    # step so the run always returns bounded partial progress. Generous by
    # default so a legitimately slow heavy-page step is never killed; set 0 to
    # disable. Env: HYDRA_AGENT_STEP_TIMEOUT.
    agent_step_timeout_seconds: float = 120.0

    # Bound for the POST-NAVIGATION recompile (refresh_schemas(settle=True)) that
    # the agent loop runs after a nav-class action. That await sits OUTSIDE the
    # per-step watchdog above, so its internal ceilings (~34s settle +
    # compile_tree's 60s deadline) previously added up to ~94s per nav step that
    # no budget counted -- the measured cause of the 87-103s/step heavy tail on
    # the live board (vs a 36.8s/step median). Declared as a real field rather
    # than a getattr-only default so it is actually tunable.
    # 0 disables the bound. Env: HYDRA_POST_NAV_RECOMPILE_TIMEOUT.
    post_nav_recompile_timeout_seconds: float = 60.0

    # How long a session stays pinned awaiting a human decision (financial /
    # destructive confirmation, or MFA) before it is reaped and the approval
    # window closes. Env: HYDRA_HUMAN_PAUSE_TIMEOUT.
    human_pause_timeout_seconds: float = 3600.0

    # Hard bound on a local browser launch so a missing/broken Chromium fails
    # fast with an actionable error instead of hanging. Env: HYDRA_BROWSER_LAUNCH_TIMEOUT.
    browser_launch_timeout_seconds: float = 60.0

    # OUTER watchdog for a whole mount(). The per-step watchdog wraps only a
    # call_tool await inside the agent loop, and wall_budget_seconds is checked
    # BETWEEN turns, so a mount that never returns is reached by NEITHER -- live board
    # C15 hard-timed-out at 598s reporting steps=0, having never got past mount.
    # Several awaits inside the launch path are also unbounded individually
    # (_connect_cdp, _configure_tls, add_init_script), so their ceilings can sum past
    # any single bound. Generous by default: a real mount measures 48-70s.
    # 0 disables the watchdog and restores the old unbounded await.
    # Env: HYDRA_MOUNT_TIMEOUT.
    mount_timeout_seconds: float = 240.0

    # Bound for the post-navigation settle inside refresh_schemas. Was read via
    # getattr(config, "recompile_settle_timeout_s", 8.0) in sdk.refresh_schemas but
    # never DECLARED, so it was permanently 8.0 -- a phantom knob, which is worse
    # than no knob because it invites tuning that silently does nothing.
    # Env: HYDRA_RECOMPILE_SETTLE_TIMEOUT.
    recompile_settle_timeout_s: float = 8.0

    # Bound for the GOAL-VALUE settle that runs at the end of that same settle:
    # a bounded wait for the value KIND the goal implies (price/date/count/...)
    # to actually appear on the page before the AXTree is compiled over it.
    # MEASURED on ticketmaster event pages (3 samples): networkidle fired at
    # 3.7s/7.3s/never and the body cleared the render-wait threshold within ~1s,
    # while the first PRICE appeared at 26.1s/16.2s -- so both existing signals
    # said "settled" 9-19s before the answer existed.
    # Only ever spent when the goal implies a kind AND that kind is absent; a
    # page that already shows the value costs one page.evaluate.
    # Env: HYDRA_VALUE_SETTLE_TIMEOUT.
    value_settle_timeout_s: float = 20.0

    # TOTAL goal-value settle a single session may spend, across all its
    # recompiles. The per-wait bound above is not enough on its own: a 16-step
    # run on a page that never shows the value would spend 16x20s = 320s of a
    # 420s wall waiting for something that is not coming. This is the bound that
    # makes the capability safe to leave running unattended. Env:
    # HYDRA_VALUE_SETTLE_BUDGET.
    value_settle_budget_s: float = 45.0

    # Total deadline for Head 2's AXTree read (all attempts combined: CDP, the
    # aria_snapshot fallback, and the retry). Was read via getattr(config,
    # "ax_total_deadline_seconds", ax_timeout * 4) in head2_compiler and never
    # declared. Env: HYDRA_AX_TOTAL_DEADLINE.
    ax_total_deadline_seconds: float = 60.0

    # Browser-as-probe defaults (Section 7-B)
    probe_default_budget_seconds: int = 30
    probe_default_budget_actions: int = 20
    probe_default_max_requests: int = 200
    probe_stop_on_structured_match: bool = True
    probe_min_structured_caps_to_skip: int = 3

    # Knowledge Archive — deterministic trace replay (Head 8).
    # When True, sdk.run() replays a known-good cached action sequence for a
    # domain+goal (and records successful live runs for future replay). Set to
    # False to always plan live (and never write traces). Env: HYDRA_ENABLE_REPLAY
    enable_replay: bool = True
    # Env: HYDRA_REQUIRE_REPLAY_VERIFICATION
    require_replay_verification: bool = False

    # Task 12 (H8 live web memory) — retention / tenancy / freshness knobs.
    # Values are threaded to KnowledgeArchive.prune() / tenant-scoped methods.
    # Defaults below are duplicated literals (not an import) mirroring
    # hydra_aci/heads/head8_archive.py's module constants
    # _DEFAULT_MAX_PROFILE_AGE_SECONDS (7 days) / _DEFAULT_MAX_TRACES_PER_DOMAIN
    # (500) — config.py must not import the heads package. Because prune()
    # resolves via ``getattr(config, name, None) or _DEFAULT_*``, a config
    # instance that already carries the real number is equivalent at runtime
    # to the old None-triggers-fallback path; either value still overridable
    # via env or by passing an explicit value to prune().
    # Env: HYDRA_ARCHIVE_MAX_PROFILE_AGE_SECONDS
    archive_max_profile_age_seconds: Optional[int] = 7 * 24 * 3600
    # Env: HYDRA_ARCHIVE_MAX_TRACES_PER_DOMAIN
    archive_max_traces_per_domain: Optional[int] = 500
    # Default tenant/namespace key used when a caller does not specify one.
    # Backward-compatible: existing single-tenant callers are unaffected.
    # Env: HYDRA_ARCHIVE_TENANT (preferred) or HYDRA_ARCHIVE_DEFAULT_TENANT
    # (legacy alias, still honored).
    archive_default_tenant: str = "default"
    # Per-source-type freshness TTL overrides (seconds), keyed by
    # hydra_aci.memory.freshness.SourceType value (e.g. "openapi", "dom").
    # Overrides hydra_aci.memory.freshness.DEFAULT_SOURCE_TTL_SECONDS.
    # Env: HYDRA_ARCHIVE_FRESHNESS_TTL_OVERRIDES ("openapi:600,dom:60")
    archive_freshness_ttl_overrides: Dict[str, int] = field(default_factory=dict)
    # Task 12 Wave 3: opt-in warm-mount/replay read-time freshness-
    # revalidation switch. When True, HydraSDK auto-constructs a
    # hydra_aci.memory.freshness.FreshnessChecker backed by a real httpx
    # conditional GET/HEAD probe (hydra_aci.memory.freshness.
    # HttpxConditionalProbe) and consults it on every warm-mount cache hit
    # (sdk._check_cache) and warm sdk.execute() replay-fast-path lookup.
    # Default False preserves all prior behavior exactly: no network calls
    # are added to any existing warm-mount/replay path unless a caller
    # either flips this on or passes freshness_checker=... explicitly.
    # Env: HYDRA_ARCHIVE_WARM_MOUNT_REVALIDATE
    archive_warm_mount_revalidate: bool = False
    # Task 13b: populate a Head 8 content snapshot on a successful,
    # non-authenticated scrape/extract-document fetch (the structured-first
    # fetch ladder's static rung), so a repeat fetch of the same URL can hit
    # ``FetchLadder._from_cache`` (still freshness-gated -- see Task 12's
    # ``FreshnessChecker``) instead of re-fetching. Default True is the
    # amortized-speed win; set False to opt out entirely (e.g. a deployment
    # that never wants scraped content persisted to disk).
    # Env: HYDRA_ARCHIVE_CACHE_SCRAPES
    archive_cache_scrapes: bool = True

    # Task 2 (goal-only destination resolution, plan.md 2A.6): an optional,
    # deliberately-configured self-hosted SearXNG endpoint the
    # `runtime.search_backends` public-discovery backend may call through
    # Hydra egress. ``None`` (default) means SearXNG is OFF -- the built-in
    # well-known-directory/H8/MCP-catalog discovery path never depends on it.
    # Env: HYDRA_SEARXNG_BASE_URL
    searxng_base_url: Optional[str] = None

    # API-first: when True, sdk.execute() satisfies a goal via a discovered
    # API (Head 1) WITHOUT launching the browser when a matching API tool
    # exists, falling back to the full browser pipeline otherwise. The browser
    # path is never removed — this only adds a faster, cheaper skip.
    # Env: HYDRA_API_FIRST
    api_first: bool = True

    # Logging
    log_level: str = "INFO"

    def __post_init__(self):
        """Load overrides from environment variables."""
        self.screenshots_dir = Path(os.environ.get("HYDRA_SCREENSHOTS_DIR", str(self.screenshots_dir)))
        self.archive_db_path = Path(os.environ.get("HYDRA_ARCHIVE_DB", str(self.archive_db_path)))

        browsers_path = os.environ.get("HYDRA_BROWSERS_PATH") or os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        if browsers_path:
            self.playwright_browsers_path = Path(browsers_path)
        # P2.5: No hardcoded developer path fallback in production code.

        if self.playwright_browsers_path:
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(self.playwright_browsers_path)
        self.headless = os.environ.get("HYDRA_HEADLESS", str(self.headless)).lower() in ("true", "1", "yes")
        self.enable_replay = os.environ.get("HYDRA_ENABLE_REPLAY", str(self.enable_replay)).lower() in ("true", "1", "yes")
        self.require_replay_verification = os.environ.get(
            "HYDRA_REQUIRE_REPLAY_VERIFICATION",
            str(self.require_replay_verification),
        ).lower() in ("true", "1", "yes")
        self.searxng_base_url = os.environ.get("HYDRA_SEARXNG_BASE_URL", self.searxng_base_url) or None

        # Task 12 (H8 live web memory) retention/tenancy/freshness knobs.
        archive_max_profile_age_env = os.environ.get("HYDRA_ARCHIVE_MAX_PROFILE_AGE_SECONDS")
        if archive_max_profile_age_env:
            self.archive_max_profile_age_seconds = int(archive_max_profile_age_env)
        archive_max_traces_env = os.environ.get("HYDRA_ARCHIVE_MAX_TRACES_PER_DOMAIN")
        if archive_max_traces_env:
            self.archive_max_traces_per_domain = int(archive_max_traces_env)
        self.archive_default_tenant = os.environ.get(
            "HYDRA_ARCHIVE_TENANT",
            os.environ.get("HYDRA_ARCHIVE_DEFAULT_TENANT", self.archive_default_tenant),
        )
        archive_ttl_overrides_env = os.environ.get("HYDRA_ARCHIVE_FRESHNESS_TTL_OVERRIDES")
        if archive_ttl_overrides_env:
            overrides: Dict[str, int] = {}
            for pair in archive_ttl_overrides_env.split(","):
                pair = pair.strip()
                if not pair or ":" not in pair:
                    continue
                key, _, value = pair.partition(":")
                key = key.strip()
                value = value.strip()
                if key and value:
                    overrides[key] = int(value)
            if overrides:
                self.archive_freshness_ttl_overrides = overrides
        self.archive_warm_mount_revalidate = os.environ.get(
            "HYDRA_ARCHIVE_WARM_MOUNT_REVALIDATE",
            str(self.archive_warm_mount_revalidate),
        ).lower() in ("true", "1", "yes")
        self.archive_cache_scrapes = os.environ.get(
            "HYDRA_ARCHIVE_CACHE_SCRAPES",
            str(self.archive_cache_scrapes),
        ).lower() in ("true", "1", "yes")
        self.api_first = os.environ.get("HYDRA_API_FIRST", str(self.api_first)).lower() in ("true", "1", "yes")
        self.log_level = os.environ.get("HYDRA_LOG_LEVEL", self.log_level)
        # ...and actually APPLY it. Reading the env var into this attribute was all
        # that ever happened, so `HYDRA_LOG_LEVEL=INFO` left every `hydra_aci.*`
        # logger at its inherited WARNING and the knob did nothing. That is not
        # cosmetic: an operator cannot raise the level to diagnose a live run, and
        # during this session's C11 investigation a run launched with
        # HYDRA_LOG_LEVEL=INFO to check whether the in-loop grounding bounce fired
        # (it logs at logger.info) came back with zero INFO lines -- which reads as
        # "the bounce never fired" when the line could never have been emitted.
        # Same defect class as the timeout knobs made real in 4cdbeb7.
        #
        # Applied ONLY when the env var is explicitly set, so default behaviour is
        # unchanged: the config default happens to be "INFO", and forcing that
        # would make Hydra chatty for every embedder that never asked. Level only --
        # no handler is installed and `propagate` is left alone, because changing
        # either would break pytest's caplog for hydra_aci loggers.
        _log_level_env = os.environ.get("HYDRA_LOG_LEVEL")
        if _log_level_env:
            _resolved = getattr(logging, _log_level_env.strip().upper(), None)
            if isinstance(_resolved, int):
                _hydra_logger = logging.getLogger("hydra_aci")
                _hydra_logger.setLevel(_resolved)
                # The level alone is not enough. Records that pass this logger's
                # check propagate to root, and an application that never called
                # logging.basicConfig() has NO root handler -- so Python's "handler
                # of last resort" emits WARNING and above only, and every INFO
                # record is dropped at output. Setting this env var is an explicit
                # request for diagnostics, so ensure output is actually reachable.
                #
                # Only when the application configured nothing anywhere, so we never
                # duplicate its own logging. `propagate` is left True: flipping it
                # would break pytest's caplog for every hydra_aci logger.
                if not _hydra_logger.handlers and not logging.getLogger().handlers:
                    _handler = logging.StreamHandler()
                    _handler.setFormatter(
                        logging.Formatter("%(levelname)s %(name)s: %(message)s")
                    )
                    _hydra_logger.addHandler(_handler)
        self.engine = os.environ.get("HYDRA_ENGINE", self.engine)
        self.cdp_endpoint = os.environ.get("HYDRA_CDP_ENDPOINT", self.cdp_endpoint)
        self.persistent_profile_dir = os.environ.get(
            "HYDRA_PROFILE_DIR", self.persistent_profile_dir
        )
        self.browser_backend = os.environ.get("HYDRA_BROWSER_BACKEND", self.browser_backend)
        stealth_preferred_env = os.environ.get("HYDRA_STEALTH_PREFERRED")
        if stealth_preferred_env is not None:
            self.stealth_preferred = stealth_preferred_env.lower() in ("1", "true", "yes", "on")
        camoufox_disable_coop = os.environ.get("HYDRA_CAMOUFOX_DISABLE_COOP")
        if camoufox_disable_coop is not None:
            self.camoufox_disable_coop = camoufox_disable_coop.lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
        self.lightpanda_url = os.environ.get("HYDRA_LIGHTPANDA_URL", self.lightpanda_url)

        self.vault_key = os.environ.get("HYDRA_VAULT_KEY", self.vault_key)
        self.capsolver_api_key = os.environ.get("CAPSOLVER_API_KEY", self.capsolver_api_key)
        self.twocaptcha_api_key = os.environ.get("TWOCAPTCHA_API_KEY", self.twocaptcha_api_key)
        self.capmonster_api_key = os.environ.get("CAPMONSTER_API_KEY", self.capmonster_api_key)
        self.anticaptcha_api_key = os.environ.get("ANTICAPTCHA_API_KEY", self.anticaptcha_api_key)
        self.nopecha_api_key = os.environ.get("NOPECHA_API_KEY", self.nopecha_api_key)
        self.captcha_provider = os.environ.get("HYDRA_CAPTCHA_PROVIDER", self.captcha_provider)
        captcha_provider_timeout = os.environ.get("HYDRA_CAPTCHA_PROVIDER_TIMEOUT")
        if captcha_provider_timeout:
            self.captcha_provider_timeout = float(captcha_provider_timeout)
        captcha_total_timeout = os.environ.get("HYDRA_CAPTCHA_TOTAL_TIMEOUT")
        if captcha_total_timeout:
            self.captcha_total_timeout = float(captcha_total_timeout)
        captcha_failure_threshold = os.environ.get("HYDRA_CAPTCHA_FAILURE_THRESHOLD")
        if captcha_failure_threshold:
            self.captcha_failure_threshold = max(1, int(captcha_failure_threshold))
        captcha_cooldown = os.environ.get("HYDRA_CAPTCHA_COOLDOWN_SECONDS")
        if captcha_cooldown:
            self.captcha_cooldown_seconds = max(0.1, float(captcha_cooldown))

        # Authorized-use gating (P4-3)
        authorized_use_env = os.environ.get("HYDRA_AUTHORIZED_USE")
        if authorized_use_env is not None:
            self.authorized_use = authorized_use_env.lower() in ("1", "true", "yes", "on")
        authorized_domains_env = os.environ.get("HYDRA_AUTHORIZED_DOMAINS")
        if authorized_domains_env:
            self.authorized_domains = [d.strip() for d in authorized_domains_env.split(",") if d.strip()]

        gated_effects_env = os.environ.get("HYDRA_AUTONOMY_GATED_EFFECTS")
        if gated_effects_env is not None:
            self.autonomy_gated_side_effects = [
                t.strip().lower() for t in gated_effects_env.split(",") if t.strip()
            ]

        # Stealth mode: the persisted setting (written by ``hydra-setup``)
        # enables it; an explicit ``HYDRA_STEALTH_MODE`` env var overrides in
        # either direction (highest precedence). A constructor-passed True is
        # preserved.
        if not self.stealth_mode:
            if load_persisted_settings().get("stealth_mode") is True:
                self.stealth_mode = True
        stealth_env = os.environ.get("HYDRA_STEALTH_MODE")
        if stealth_env is not None:
            self.stealth_mode = stealth_env.lower() in ("1", "true", "yes", "on")

        # DependencyMode: the persisted setting (written by
        # `hydra-setup --augmented`) enables "augmented"; an explicit
        # HYDRA_DEPENDENCY_MODE env var overrides in either direction
        # (highest precedence). A constructor-passed "augmented" is
        # preserved. Merely finding a vendor key never flips this.
        if self.dependency_mode == "builtin":
            persisted_dependency_mode = load_persisted_settings().get("dependency_mode")
            if persisted_dependency_mode == "augmented":
                self.dependency_mode = "augmented"
        dependency_mode_env = os.environ.get("HYDRA_DEPENDENCY_MODE")
        if dependency_mode_env is not None:
            normalized_dependency_mode = dependency_mode_env.strip().lower()
            if normalized_dependency_mode in ("builtin", "augmented"):
                self.dependency_mode = normalized_dependency_mode

        # Compliance (P4-1, P4-2)
        respect_robots_env = os.environ.get("HYDRA_RESPECT_ROBOTS")
        if respect_robots_env is not None:
            self.respect_robots = respect_robots_env.lower() in ("1", "true", "yes", "on")
        rate_limit_rps_env = os.environ.get("HYDRA_RATE_LIMIT_RPS")
        if rate_limit_rps_env:
            self.rate_limit_rps = float(rate_limit_rps_env)
        rate_limit_per_domain_env = os.environ.get("HYDRA_RATE_LIMIT_PER_DOMAIN")
        if rate_limit_per_domain_env is not None:
            self.rate_limit_per_domain = rate_limit_per_domain_env.lower() in ("1", "true", "yes", "on")

        reader_proxy_enabled_env = os.environ.get("HYDRA_READER_PROXY_ENABLED")
        if reader_proxy_enabled_env is not None:
            self.reader_proxy_enabled = reader_proxy_enabled_env.lower() in ("1", "true", "yes", "on")
        reader_proxy_url_env = os.environ.get("HYDRA_READER_PROXY_URL")
        if reader_proxy_url_env:
            self.reader_proxy_url = reader_proxy_url_env

        # Tunables (P1-5)
        api_timeout_env = os.environ.get("HYDRA_API_TIMEOUT")
        if api_timeout_env:
            self.api_timeout = float(api_timeout_env)
        api_max_connections_env = os.environ.get("HYDRA_API_MAX_CONNECTIONS")
        if api_max_connections_env:
            self.api_max_connections = int(api_max_connections_env)
        api_max_keepalive_env = os.environ.get("HYDRA_API_MAX_KEEPALIVE")
        if api_max_keepalive_env:
            self.api_max_keepalive = int(api_max_keepalive_env)
        click_delay_env = os.environ.get("HYDRA_CLICK_DELAY")
        if click_delay_env:
            self.click_delay = float(click_delay_env)
        ws_max_size_env = os.environ.get("HYDRA_WS_MAX_SIZE")
        if ws_max_size_env:
            self.ws_max_size = int(ws_max_size_env)
        ws_origins_env = os.environ.get("HYDRA_WS_ALLOWED_ORIGINS")
        if ws_origins_env:
            self.ws_allowed_origins = tuple(
                part.strip() for part in ws_origins_env.split(",") if part.strip()
            )
        ws_ping_interval_env = os.environ.get("HYDRA_WS_PING_INTERVAL")
        if ws_ping_interval_env:
            self.ws_ping_interval = float(ws_ping_interval_env)

        self.tls_ja4_fingerprint = os.environ.get("HYDRA_TLS_JA4", self.tls_ja4_fingerprint)
        tls_version = os.environ.get("HYDRA_TLS_VERSION")
        if tls_version:
            self.tls_client_hello_version = int(tls_version)
        tls_ciphers_env = os.environ.get("HYDRA_TLS_CIPHERS")
        if tls_ciphers_env:
            self.tls_cipher_suites = [int(c.strip(), 16) for c in tls_ciphers_env.split(",") if c.strip()]

        ttl = os.environ.get("HYDRA_SESSION_TTL")
        if ttl:
            self.session_ttl_seconds = int(ttl)

        hitl_interactive_env = os.environ.get("HYDRA_HITL_INTERACTIVE")
        if hitl_interactive_env is not None:
            self.hitl_interactive = hitl_interactive_env.lower() in ("true", "1", "yes")

        hitl_timeout_env = os.environ.get("HYDRA_HITL_TIMEOUT")
        if hitl_timeout_env:
            self.hitl_timeout_seconds = int(hitl_timeout_env)

        scout_timeout_env = os.environ.get("HYDRA_SCOUT_TIMEOUT")
        if scout_timeout_env:
            self.scout_timeout_seconds = int(scout_timeout_env)

        scout_concurrent_env = os.environ.get("HYDRA_SCOUT_MAX_CONCURRENT")
        if scout_concurrent_env:
            self.scout_max_concurrent = int(scout_concurrent_env)
        scout_retries_env = os.environ.get("HYDRA_SCOUT_MAX_RETRIES")
        if scout_retries_env:
            self.scout_max_retries = int(scout_retries_env)

        sniffer_max_calls_env = os.environ.get("HYDRA_SNIFFER_MAX_CALLS")
        if sniffer_max_calls_env:
            self.sniffer_max_calls = int(sniffer_max_calls_env)

        autonomous_steps_env = os.environ.get("HYDRA_AUTONOMOUS_MAX_STEPS")
        if autonomous_steps_env:
            self.autonomous_max_steps = max(1, int(autonomous_steps_env))

        agent_step_timeout_env = os.environ.get("HYDRA_AGENT_STEP_TIMEOUT")
        if agent_step_timeout_env:
            # 0 (or negative) disables the per-step watchdog; otherwise clamp
            # to a non-negative float.
            self.agent_step_timeout_seconds = max(0.0, float(agent_step_timeout_env))

        post_nav_recompile_env = os.environ.get("HYDRA_POST_NAV_RECOMPILE_TIMEOUT")
        if post_nav_recompile_env:
            # 0 (or negative) disables the bound; otherwise clamp non-negative.
            self.post_nav_recompile_timeout_seconds = max(
                0.0, float(post_nav_recompile_env)
            )

        human_pause_env = os.environ.get("HYDRA_HUMAN_PAUSE_TIMEOUT")
        if human_pause_env:
            self.human_pause_timeout_seconds = max(1.0, float(human_pause_env))

        recompile_settle_env = os.environ.get("HYDRA_RECOMPILE_SETTLE_TIMEOUT")
        if recompile_settle_env:
            self.recompile_settle_timeout_s = max(0.0, float(recompile_settle_env))

        value_settle_env = os.environ.get("HYDRA_VALUE_SETTLE_TIMEOUT")
        if value_settle_env:
            # 0 disables the goal-value settle entirely.
            self.value_settle_timeout_s = max(0.0, float(value_settle_env))

        value_settle_budget_env = os.environ.get("HYDRA_VALUE_SETTLE_BUDGET")
        if value_settle_budget_env:
            self.value_settle_budget_s = max(0.0, float(value_settle_budget_env))

        ax_deadline_env = os.environ.get("HYDRA_AX_TOTAL_DEADLINE")
        if ax_deadline_env:
            self.ax_total_deadline_seconds = max(1.0, float(ax_deadline_env))

        mount_timeout_env = os.environ.get("HYDRA_MOUNT_TIMEOUT")
        if mount_timeout_env:
            # 0 (or negative) disables the outer mount watchdog.
            self.mount_timeout_seconds = max(0.0, float(mount_timeout_env))

        browser_launch_env = os.environ.get("HYDRA_BROWSER_LAUNCH_TIMEOUT")
        if browser_launch_env:
            self.browser_launch_timeout_seconds = max(1.0, float(browser_launch_env))

        scout_discovery_env = os.environ.get("HYDRA_SCOUT_DISCOVERY_BUDGET")
        if scout_discovery_env:
            self.scout_discovery_budget_seconds = max(1.0, float(scout_discovery_env))

        probe_seconds_env = os.environ.get("HYDRA_PROBE_DEFAULT_BUDGET_SECONDS")
        if probe_seconds_env:
            self.probe_default_budget_seconds = int(probe_seconds_env)
        probe_actions_env = os.environ.get("HYDRA_PROBE_DEFAULT_BUDGET_ACTIONS")
        if probe_actions_env:
            self.probe_default_budget_actions = int(probe_actions_env)
        probe_requests_env = os.environ.get("HYDRA_PROBE_DEFAULT_MAX_REQUESTS")
        if probe_requests_env:
            self.probe_default_max_requests = int(probe_requests_env)
        probe_stop_env = os.environ.get("HYDRA_PROBE_STOP_ON_STRUCTURED_MATCH")
        if probe_stop_env is not None:
            self.probe_stop_on_structured_match = probe_stop_env.lower() in ("1", "true", "yes", "on")
        probe_min_caps_env = os.environ.get("HYDRA_PROBE_MIN_STRUCTURED_CAPS_TO_SKIP")
        if probe_min_caps_env:
            self.probe_min_structured_caps_to_skip = int(probe_min_caps_env)

        default_ua_env = os.environ.get("HYDRA_DEFAULT_USER_AGENT")
        if default_ua_env:
            self.default_user_agent = default_ua_env

        signature_agent_env = os.environ.get("HYDRA_SIGNATURE_AGENT")
        if signature_agent_env:
            self.signature_agent = signature_agent_env.strip().rstrip("/")
        signature_format_env = os.environ.get("HYDRA_SIGNATURE_AGENT_FORMAT")
        if signature_format_env:
            self.signature_agent_format = signature_format_env.strip().lower()

        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        # Ensure the archive DB's parent directory exists (lazily, safely) —
        # covers both the relocated default (a platformdirs user-data dir)
        # and any explicit/env-provided path with a not-yet-created parent.
        try:
            self.archive_db_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Best-effort: if the parent can't be created (e.g. read-only
            # filesystem, sandboxed environment), defer the failure to the
            # actual archive open, which already surfaces a clear error.
            pass

    def is_capability_allowed(self, domain: str) -> bool:
        """Return True if gated capabilities are authorized for *domain*.

        Authorization model (frictionless one-time acceptance):
          authorized = one-time persistent grant OR HYDRA_AUTHORIZED_USE env
                       OR the legacy ``authorized_use`` config flag
          allowed    = authorized AND (no allowlist OR domain in allowlist)

        The one-time acceptance (see :mod:`hydra_aci.authorization`) covers all
        targets, so ``authorized_domains`` is now an OPTIONAL extra scoping
        restriction rather than a requirement. The legacy ``authorized_use``
        flag and ``HYDRA_AUTHORIZED_USE`` env override remain supported for
        backward compatibility and CI/headless use.

        Stealth mode short-circuits this: when the operator has opted into
        stealth (see :attr:`stealth_mode`), gated capabilities
        (challenge/captcha/2FA resolution) are authorized everywhere and
        auto-engaged with no per-target gate — the one-time setup opt-in IS the
        authorization.
        """
        if self.stealth_mode:
            return True
        try:
            from .authorization import is_authorized
            authorized = is_authorized() or self.authorized_use
        except Exception:
            authorized = self.authorized_use
        if not authorized:
            return False
        if not self.authorized_domains:
            return True
        return domain in self.authorized_domains

    def pick_user_agent(self) -> str:
        """Returns a user agent string — either the configured default or from a coherent profile."""
        return self.default_user_agent or self.pick_fingerprint_profile()[0]

    def pick_viewport(self) -> Dict[str, int]:
        """Returns a viewport dict — either the configured default or a random one from the pool."""
        return self.default_viewport or random.choice(_VIEWPORT_POOL)

    def pick_locale(self) -> str:
        """Returns a locale string — either the configured default or from a coherent profile."""
        return self.default_locale or self.pick_fingerprint_profile()[1]

    def pick_timezone(self) -> str:
        """Returns a timezone string — either the configured default or from a coherent profile."""
        return self.default_timezone or self.pick_fingerprint_profile()[2]

    def pick_fingerprint_profile(self) -> Tuple[str, str, str]:
        """P3.4: Returns a coherent (user_agent, locale, timezone) bundle — always internally consistent."""
        return random.choice(_FINGERPRINT_PROFILES)

    def pick_proxy(self) -> Optional[Dict[str, str]]:
        """P3.3: Returns a random proxy from the pool in Playwright proxy dict format, or None."""
        if not self.proxy_pool:
            return None
        proxy_url = random.choice(self.proxy_pool)
        return {"server": proxy_url}
