import asyncio
import os
import hashlib
import logging
from pathlib import Path
import urllib.parse
from typing import Awaitable, Optional, Dict, Any, List, TYPE_CHECKING, cast

from .config import HydraConfig
from .egress import EgressDenied
from .heads.head5_camouflage import FingerprintProfile

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Playwright, ProxySettings

logger = logging.getLogger("hydra_aci.enclave")

#: Debug ports a browser is conventionally started on. 9222 is Chrome/Edge's
#: documented default; 9223 is the usual second instance; 9229 is Node/Electron's.
_CDP_DISCOVERY_PORTS: tuple[int, ...] = (9222, 9223, 9229)
#: A closed port answers immediately; this only bounds a pathological hang.
_CDP_DISCOVERY_TIMEOUT_S = 0.6

#: Ceiling on a single Playwright ACTION (click/fill/select/press/hover) on any
#: page this enclave owns. Playwright's default is 30_000, which is a seventh of
#: a board class's ~200s wall spent on ONE doomed actuator -- measured live when
#: `select_option` waited the full 30s for a control inside a collapsed panel.
#:
#: 10s is chosen against the two neighbouring bounds rather than picked: this
#: module's `goto` gets 45s (a whole page load) and `_settle_after_server_work`
#: already spends up to 15s per submit. An actuator acts on an element that is
#: expected to exist, so it needs the same order as a settle, not as a load --
#: generous enough for a slow hydration, three times tighter than the default.
#: Navigation is NOT bounded here; `set_default_navigation_timeout` stays unset.
_ACTUATOR_TIMEOUT_MS = 10_000


def _probe_cdp_port(port: int) -> Optional[Dict[str, Any]]:
    """Ask 127.0.0.1:*port* whether it is a browser. None if it is not."""
    import json
    import urllib.request

    url = f"http://127.0.0.1:{port}/json/version"
    with urllib.request.urlopen(url, timeout=_CDP_DISCOVERY_TIMEOUT_S) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    return payload if isinstance(payload, dict) else None


def discover_local_cdp_endpoint(
    probe: Any = None, ports: Optional[tuple[int, ...]] = None
) -> Optional[str]:
    """A debug endpoint already listening on this machine, or None.

    THE MOAT IS AN UNBEATABLE WEB EXPERIENCE WITH AS LITTLE HUMAN ASSISTANCE AS
    NEEDED. CDP attach is the one route measured to reach content every other
    configuration is refused on -- but it engaged only when a human both started
    the browser with `--remote-debugging-port` AND exported
    `HYDRA_CDP_ENDPOINT`. Two manual steps make it an experiment, not a product.
    This removes the second: if a port is already open, Hydra finds it.

    NOT a wall-defeating trick, and the measurement says so plainly: a fresh
    browser identity does NOT get past the 403s. Six configurations were tested
    -- httpx, curl-cffi across three JA3 profiles, the Jina proxy, chromium
    headless, chromium headful with a persistent profile, patchright headless,
    and patchright driving REAL Chrome headful with a profile -- and every one is
    refused while example.com returns 200. What works is a session that has
    ALREADY passed, which is exactly what an operator's running browser is.

    Deliberately conservative, because this is someone else's browser:
      * LOOPBACK ONLY -- a discovered remote debugger would be another machine's;
      * the payload must look like a browser (a `Browser` string AND a
        `webSocketDebuggerUrl`), so an unrelated local service is never driven;
      * an explicitly configured endpoint always wins -- see the caller;
      * nothing listening returns None and the normal chromium path is unchanged.
    """
    probe_fn = probe or _probe_cdp_port
    for port in (ports or _CDP_DISCOVERY_PORTS):
        try:
            payload = probe_fn(port)
        except Exception:  # noqa: BLE001 - a closed port is the normal answer
            continue
        if not isinstance(payload, dict):
            continue
        if not str(payload.get("Browser") or "").strip():
            continue
        if not str(payload.get("webSocketDebuggerUrl") or "").strip():
            continue
        return f"http://127.0.0.1:{port}"
    return None


def _is_in_container() -> bool:
    """Detect whether the process is running inside a container or as root.

    Detection order:
    1. ``HYDRA_IN_CONTAINER`` env var is truthy.
    2. ``HYDRA_NO_SANDBOX`` env var is truthy (explicit opt-in).
    3. ``os.geteuid() == 0`` where available (Linux root → sandbox is broken).
    4. Presence of ``/.dockerenv`` (Docker).
    5. ``/proc/1/cgroup`` contains "docker" or "lxc" (cgroup-based detection).

    Returns ``True`` only when one of those conditions is met so that
    ``--no-sandbox`` is **not** passed on normal developer workstations,
    reducing Chromium's renderer-isolation attack surface.
    """
    # Explicit opt-in env vars
    for var in ("HYDRA_IN_CONTAINER", "HYDRA_NO_SANDBOX"):
        val = os.environ.get(var, "")
        if val.lower() in ("1", "true", "yes", "on"):
            return True

    # Running as root (Linux) — Chromium refuses to start with sandbox as root
    if hasattr(os, "geteuid") and os.geteuid() == 0:  # type: ignore[attr-defined]
        return True

    # Docker / OCI container marker file
    if os.path.exists("/.dockerenv"):
        return True

    # cgroup-based detection (Linux containers)
    try:
        with open("/proc/1/cgroup") as fh:
            cgroup_content = fh.read()
        if "docker" in cgroup_content or "lxc" in cgroup_content:
            return True
    except OSError:
        pass

    return False

_STEALTH_SCRIPTS_BASE = [
    # 1. Hide webdriver flag -- return `false` (what real Chrome reports), not
    #    `undefined`: a deleted/undefined property is itself a detection signal.
    "Object.defineProperty(navigator, 'webdriver', {get: () => false, configurable: true});",
    # 2. Minimal chrome.runtime stub — extended per-session below
    "window.chrome = window.chrome || {runtime: {}, loadTimes: function(){}, csi: function(){}, app: {}};",
    # 3. Permissions consistency
    """(function() {
        const originalQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = function(parameters) {
            if (parameters.name === 'notifications') {
                return Promise.resolve({state: Notification.permission});
            }
            if (parameters.name === 'clipboard-read' || parameters.name === 'clipboard-write') {
                return Promise.resolve({state: 'prompt'});
            }
            return originalQuery.call(this, parameters);
        };
    })();""",
    # 4. WebRTC IP leak prevention — disable non-proxied candidates
    """(function() {
        if (typeof RTCPeerConnection === 'undefined') return;
        const _origRTC = window.RTCPeerConnection;
        function PatchedRTC(config, constraints) {
            if (config && config.iceServers) {
                // Keep only TURN servers (which go through a proxy); drop STUN
                config.iceServers = config.iceServers.filter(function(s) {
                    var url = (s.urls || s.url || '');
                    if (Array.isArray(url)) url = url[0] || '';
                    return String(url).startsWith('turn:');
                });
            }
            return new _origRTC(config, constraints);
        }
        PatchedRTC.prototype = _origRTC.prototype;
        Object.defineProperty(PatchedRTC, 'generateCertificate', {
            get: function() { return _origRTC.generateCertificate; }
        });
        window.RTCPeerConnection = PatchedRTC;
    })();""",
]


# ---------------------------------------------------------------------------
# GPU strings that appear in real browsers — used for WebGL spoofing.
# Index into this list is determined per-session by the seed.
# ---------------------------------------------------------------------------
_WEBGL_GPU_PROFILES = [
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1080 Ti Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 620 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 580 Series Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 2070 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Apple", "Apple M1"),
    ("Apple", "Apple M2"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
]

# Hardware concurrency options that appear in real browsers
_HW_CONCURRENCY_OPTIONS = [2, 4, 6, 8, 12, 16]

# Device memory options (GiB) — must be powers of two in range [0.25, 8]
_DEVICE_MEMORY_OPTIONS = [2, 4, 8]

# Screen resolutions consistent with the viewport pool in config.py
_SCREEN_PROFILES = [
    (1280, 720,  1280, 800),   # width, height, avail_width, avail_height
    (1366, 768,  1366, 728),
    (1440, 900,  1440, 877),
    (1536, 864,  1536, 824),
    (1920, 1080, 1920, 1040),
    (1280, 800,  1280, 800),
]


_DEFAULT_BROWSER_LAUNCH_TIMEOUT = 60.0


def _browser_launch_timeout(config: Any = None) -> float:
    """Hard ceiling (seconds) for a single browser-engine launch. A cold camoufox
    start is ~40s (measured: camoufox 17.0s, patchright 2.3s); a launch that exceeds
    this is stuck (commonly resource exhaustion from a PRIOR leaked browser
    subprocess on a long multi-mount run -- the live board's C24/C10/C25
    ``browser=False`` 600s+ timeouts), so it is cut and degraded to the chromium
    fallback rather than hanging the whole mount to the caller's ceiling.

    Prefers the DECLARED knob ``config.browser_launch_timeout_seconds`` (which already
    absorbs ``HYDRA_BROWSER_LAUNCH_TIMEOUT``), falling back to the env var directly
    for the module-level callers that have no config to hand.

    Previously this read the env var with its OWN hardcoded default of 90 and never
    consulted config, while enclave.py's launch site read
    ``config.browser_launch_timeout_seconds`` (default 60). So the same conceptual
    ceiling was 60 in one place and 90 in another WITHIN THIS FILE, and setting the
    documented knob had no effect on the bounds that use this function -- including
    the new_context()/new_page() bounds."""
    if config is not None:
        declared = getattr(config, "browser_launch_timeout_seconds", None)
        if declared:
            try:
                return max(1.0, float(declared))
            except (TypeError, ValueError):
                pass
    try:
        return float(
            os.environ.get("HYDRA_BROWSER_LAUNCH_TIMEOUT")
            or _DEFAULT_BROWSER_LAUNCH_TIMEOUT
        )
    except (TypeError, ValueError):
        return _DEFAULT_BROWSER_LAUNCH_TIMEOUT


def _browser_close_timeout() -> float:
    """Hard ceiling (seconds) for a single teardown close step. A close that
    hangs must NOT hang teardown -- an un-reaped browser subprocess is exactly
    what leaks and exhausts resources for the next mount. Env override:
    ``HYDRA_BROWSER_CLOSE_TIMEOUT``."""
    try:
        return float(os.environ.get("HYDRA_BROWSER_CLOSE_TIMEOUT") or "15")
    except (TypeError, ValueError):
        return 15.0


def _make_int_from_seed(seed_bytes: bytes, lo: int, hi: int) -> int:
    """Derive a stable integer in [lo, hi) from seed_bytes using SHA-256."""
    digest = int.from_bytes(hashlib.sha256(seed_bytes).digest()[:4], "big")
    return lo + (digest % (hi - lo))


def _valid_session_seed(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _optional_config_str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def build_stealth_scripts(session_seed: Optional[int] = None) -> List[str]:
    """Build per-session fingerprint-evasion init scripts.

    All randomness is seeded so scripts are *stable within a session* but
    *vary across sessions*.  Pass ``session_seed=None`` to use a new random
    seed each call (default for production).  Pass an explicit integer for
    deterministic testing.

    Returns a list of JavaScript strings ready to pass to
    ``context.add_init_script()``.
    """
    import random as _random

    if session_seed is None:
        session_seed = _random.getrandbits(48)
    else:
        valid_seed = _valid_session_seed(session_seed)
        session_seed = valid_seed if valid_seed is not None else _random.getrandbits(48)

    profile = FingerprintProfile(seed=session_seed)

    # --- Derived per-session values ------------------------------------------

    # Canvas noise: a tiny deterministic XOR key per session (1-4 per channel),
    # applied only to the *last few pixels* of getImageData so pixel hashes
    # differ across sessions but the visual image is imperceptibly different.
    canvas_r = profile.canvas_r
    canvas_g = profile.canvas_g
    canvas_b = profile.canvas_b

    # WebGL GPU profile
    webgl_vendor = profile.webgl_vendor
    webgl_renderer = profile.webgl_renderer

    # AudioContext noise: tiny constant offset added to getChannelData samples
    audio_noise_str = f"{profile.audio_noise:.2e}"

    # Navigator hardware fingerprint
    hw_concurrency = profile.hw_concurrency
    device_memory = profile.device_memory

    # Screen metrics (width, height, avail_width, avail_height)
    sw = profile.screen_width
    sh = profile.screen_height
    saw = profile.screen_avail_width
    sah = profile.screen_avail_height

    scripts: List[str] = []

    # ----- 5. Navigator hardware fingerprint ----------------------------------
    scripts.append(f"""(function() {{
        try {{
            Object.defineProperty(navigator, 'hardwareConcurrency', {{
                get: function() {{ return {hw_concurrency}; }},
                configurable: true
            }});
        }} catch(e) {{}}
        try {{
            Object.defineProperty(navigator, 'deviceMemory', {{
                get: function() {{ return {device_memory}; }},
                configurable: true
            }});
        }} catch(e) {{}}
    }})();""")

    # ----- 6. Consistent plugins / mimeTypes (Chrome-like) -------------------
    scripts.append("""(function() {
        var pdfPlugin = {
            name: 'PDF Viewer',
            filename: 'internal-pdf-viewer',
            description: 'Portable Document Format',
            length: 2
        };
        var chromePdf = {
            name: 'Chrome PDF Viewer',
            filename: 'internal-pdf-viewer',
            description: 'Portable Document Format',
            length: 2
        };
        var nativeClient = {
            name: 'Native Client',
            filename: 'internal-nacl-plugin',
            description: '',
            length: 0
        };
        var pluginList = [pdfPlugin, chromePdf, nativeClient];
        try {
            Object.defineProperty(navigator, 'plugins', {
                get: function() { return pluginList; },
                configurable: true
            });
        } catch(e) {}
        var mimeList = [
            {type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format'},
            {type: 'application/x-google-chrome-pdf', suffixes: 'pdf', description: 'Portable Document Format'}
        ];
        try {
            Object.defineProperty(navigator, 'mimeTypes', {
                get: function() { return mimeList; },
                configurable: true
            });
        } catch(e) {}
    })();""")

    # ----- 7. Screen / window metrics consistency ----------------------------
    scripts.append(f"""(function() {{
        try {{
            Object.defineProperty(screen, 'width',       {{get: function() {{ return {sw};  }}, configurable: true}});
            Object.defineProperty(screen, 'height',      {{get: function() {{ return {sh};  }}, configurable: true}});
            Object.defineProperty(screen, 'availWidth',  {{get: function() {{ return {saw}; }}, configurable: true}});
            Object.defineProperty(screen, 'availHeight', {{get: function() {{ return {sah}; }}, configurable: true}});
            Object.defineProperty(screen, 'colorDepth',  {{get: function() {{ return 24; }}, configurable: true}});
            Object.defineProperty(screen, 'pixelDepth',  {{get: function() {{ return 24; }}, configurable: true}});
        }} catch(e) {{}}
    }})();""")

    # ----- 8. WebGL vendor / renderer spoofing -------------------------------
    scripts.append(f"""(function() {{
        var _getParam = WebGLRenderingContext.prototype.getParameter;
        WebGLRenderingContext.prototype.getParameter = function(param) {{
            if (param === 37445) {{ return '{webgl_vendor}'; }}   // UNMASKED_VENDOR_WEBGL
            if (param === 37446) {{ return '{webgl_renderer}'; }} // UNMASKED_RENDERER_WEBGL
            return _getParam.call(this, param);
        }};
        if (typeof WebGL2RenderingContext !== 'undefined') {{
            var _getParam2 = WebGL2RenderingContext.prototype.getParameter;
            WebGL2RenderingContext.prototype.getParameter = function(param) {{
                if (param === 37445) {{ return '{webgl_vendor}'; }}
                if (param === 37446) {{ return '{webgl_renderer}'; }}
                return _getParam2.call(this, param);
            }};
        }}
    }})();""")

    # ----- 9. Canvas fingerprint noise ---------------------------------------
    # Patch toDataURL and getImageData so each session has a unique but
    # visually imperceptible canvas hash.  The noise is XOR'd into the last
    # 12 pixels of each getImageData call to avoid perceptible colour shifts.
    scripts.append(f"""(function() {{
        var _toDataURL = HTMLCanvasElement.prototype.toDataURL;
        HTMLCanvasElement.prototype.toDataURL = function(type, quality) {{
            var ctx = this.getContext('2d');
            if (ctx) {{
                var w = this.width, h = this.height;
                if (w > 0 && h > 0) {{
                    var img = ctx.getImageData(w - 1, h - 1, 1, 1);
                    var d = img.data;
                    d[0] = (d[0] ^ {canvas_r}) & 255;
                    d[1] = (d[1] ^ {canvas_g}) & 255;
                    d[2] = (d[2] ^ {canvas_b}) & 255;
                    ctx.putImageData(img, w - 1, h - 1);
                }}
            }}
            return _toDataURL.apply(this, arguments);
        }};
        var _proto = CanvasRenderingContext2D.prototype;
        var _getImageData = _proto.getImageData;
        _proto.getImageData = function(sx, sy, sw, sh) {{
            var imageData = _getImageData.apply(this, arguments);
            var d = imageData.data;
            var len = d.length;
            if (len >= 4) {{
                d[len - 4] = (d[len - 4] ^ {canvas_r}) & 255;
                d[len - 3] = (d[len - 3] ^ {canvas_g}) & 255;
                d[len - 2] = (d[len - 2] ^ {canvas_b}) & 255;
            }}
            return imageData;
        }};
    }})();""")

    # ----- 10. AudioContext fingerprint noise --------------------------------
    scripts.append(f"""(function() {{
        var AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        var _createAnalyser = AudioCtx.prototype.createAnalyser;
        AudioCtx.prototype.createAnalyser = function() {{
            var node = _createAnalyser.apply(this, arguments);
            var _getFloat32 = node.getFloatFrequencyData.bind(node);
            node.getFloatFrequencyData = function(array) {{
                _getFloat32(array);
                for (var i = 0; i < array.length; i++) {{
                    array[i] += {audio_noise_str};
                }}
            }};
            return node;
        }};
        if (typeof OfflineAudioContext !== 'undefined') {{
            var _createBuff = OfflineAudioContext.prototype.createBuffer;
        }}
    }})();""")

    # ----- 11. chrome.runtime / permissions consistency ----------------------
    scripts.append("""(function() {
        if (!window.chrome) window.chrome = {};
        if (!window.chrome.runtime) {
            window.chrome.runtime = {
                PlatformOs: {MAC: 'mac', WIN: 'win', ANDROID: 'android', CROS: 'cros', LINUX: 'linux', OPENBSD: 'openbsd'},
                PlatformArch: {ARM: 'arm', X86_32: 'x86-32', X86_64: 'x86-64'},
                RequestUpdateCheckStatus: {THROTTLED: 'throttled', NO_UPDATE: 'no_update', UPDATE_AVAILABLE: 'update_available'},
                OnInstalledReason: {INSTALL: 'install', UPDATE: 'update', CHROME_UPDATE: 'chrome_update', SHARED_MODULE_UPDATE: 'shared_module_update'},
                OnRestartRequiredReason: {APP_UPDATE: 'app_update', OS_UPDATE: 'os_update', PERIODIC: 'periodic'},
                connect: function() {},
                sendMessage: function() {}
            };
        }
        window.chrome.loadTimes = function() {};
        window.chrome.csi = function() {};
        if (!window.chrome.app) window.chrome.app = {isInstalled: false, InstallState: {DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed'}, RunningState: {CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running'}};
    })();""")

    # ----- 12. Consistent toString for patched functions (avoid leaking patches)
    scripts.append("""(function() {
        var _toString = Function.prototype.toString;
        var nativeStr = _toString.call(function(){});
        // Mark all our patched functions as native-looking
        // (Camoufox-style: use a proxy on Function.prototype.toString)
        Function.prototype.toString = function() {
            var name = this.name || '';
            if (name === 'toDataURL' || name === 'getImageData' ||
                name === 'getParameter' || name === 'createAnalyser') {
                return 'function ' + name + '() { [native code] }';
            }
            return _toString.call(this);
        };
    })();""")

    return scripts


def _detect_stealth_backend() -> Optional[str]:
    """Detect whether a patched browser backend (patchright or camoufox) is importable.

    Returns the name of the available backend ('patchright', 'camoufox') or
    ``None`` if neither is importable.  This is purely a detection helper;
    the calling code decides whether to use the detected backend based on
    config.
    """
    for pkg in ("patchright", "camoufox"):
        try:
            __import__(pkg)
            logger.debug("Stealth backend detected: %s", pkg)
            return pkg
        except ImportError:
            pass
    return None


def _stealth_backend_available(backend: str) -> bool:
    if backend not in {"patchright", "camoufox"}:
        return False
    try:
        __import__(backend)
        return True
    except ImportError:
        return False


def _load_patchright_starter() -> Any:
    """Resolve Patchright before the live Playwright driver is stopped."""
    from patchright.async_api import async_playwright  # type: ignore[import-not-found]

    return async_playwright


class BrowserEnclave:
    def __init__(
        self,
        config: Optional[HydraConfig] = None,
        cdp_url: Optional[str] = None,
        browserbase_api_key: Optional[str] = None,
        session_seed: Optional[int] = None,
        backend_override: Optional[str] = None,
        profile_dir_override: Optional[str] = None,
    ):
        self.config = config or HydraConfig()
        self._backend_override = backend_override
        #: Per-session persistent-profile override. Lets one session use the
        #: logged-in profile without mutating the SHARED config object.
        self._profile_dir_override = profile_dir_override
        self.cdp_url = cdp_url or _optional_config_str(getattr(self.config, "cdp_endpoint", None))
        self.browserbase_api_key = browserbase_api_key
        self.playwright: Optional["Playwright"] = None
        self.browser: Optional["Browser"] = None
        #: Set instead of `browser` when config.persistent_profile_dir is used --
        #: launch_persistent_context returns a context and no Browser exists.
        self.persistent_context: Optional[Any] = None
        self.context: Optional["BrowserContext"] = None
        self.page: Optional["Page"] = None
        self.active_proxy: Optional[Dict[str, str]] = None
        self._cdp_session = None
        self.is_cdp_connection: bool = False
        self._skip_stealth_scripts: bool = False
        # Camoufox context manager (set only when the camoufox backend launches).
        self._camoufox_cm: Optional[Any] = None
        # Lazily initialised compliance objects — created on first call to
        # check_navigation_allowed() and reused for the lifetime of this enclave.
        self._robots_policy: Optional[Any] = None
        self._rate_limiter: Optional[Any] = None
        # Per-session fingerprint seed — fixed at construction time so all
        # init scripts injected into this session are internally consistent.
        # Callers may pass an explicit seed for deterministic testing.
        if session_seed is None:
            # Try to read from config; fall back to a fresh random seed.
            session_seed = getattr(self.config, "fingerprint_seed", None)
        import random as _rand
        valid_seed = _valid_session_seed(session_seed)
        self._session_seed: int = valid_seed if valid_seed is not None else _rand.getrandbits(48)
        self._fingerprint_profile = FingerprintProfile(seed=self._session_seed)
        self._fingerprint_backend: str = self._resolve_configured_backend()
        self._fingerprint_scripts_applied: bool = self._fingerprint_backend == "chromium"
        self._fingerprint_language_applied: bool = self._fingerprint_backend == "chromium"

    def _resolve_configured_backend(self) -> str:
        backend = self._backend_override or getattr(self.config, "browser_backend", "chromium")
        if backend not in ("chromium", "firefox", "webkit", "browserbase", "lightpanda", "cdp", "patchright", "camoufox"):
            backend = "chromium"
        if self.browserbase_api_key:
            # Task 3A: Browserbase is a hosted-browser vendor egress --
            # DependencyMode.BUILTIN refuses it outright (never silently
            # ignored, never silently used). BROWSERBASE_API_KEY is never
            # parsed from the environment anywhere in config.py, so this
            # only gates the explicit constructor-parameter path; merely
            # finding a vendor key elsewhere never changes modes.
            from .runtime.dependency_mode import BuiltinModeBlockedVendorError, DependencyMode, resolve_mode

            if resolve_mode(self.config) is DependencyMode.BUILTIN:
                raise BuiltinModeBlockedVendorError(
                    "browserbase is a hosted-browser vendor blocked in "
                    "DependencyMode.BUILTIN; opt in explicitly via "
                    "`hydra-setup --augmented` or HYDRA_DEPENDENCY_MODE=augmented "
                    "to use an explicitly-supplied browserbase_api_key"
                )
            return "browserbase"
        # A WHITESPACE-ONLY ENDPOINT IS CONFIGURATION NOISE, NOT CONSENT.
        # `"   "` is truthy, so `HYDRA_CDP_ENDPOINT=" "` (or a stray space in a
        # .env line) selected the CDP backend and then failed to connect to
        # nothing, having silently discarded the working default. Configuring a
        # real endpoint is a deliberate act -- nobody starts Chrome with
        # --remote-debugging-port and exports the address by accident -- and that
        # is exactly why the blank case must not be mistaken for one.
        if str(self.cdp_url or "").strip() and backend not in (
            "lightpanda", "browserbase", "patchright", "camoufox"
        ):
            return "cdp"
        # NOTHING CONFIGURED -- SO LOOK FOR ONE OURSELVES. The moat is an
        # unbeatable web experience with as little human assistance as needed,
        # and requiring the operator to both start the browser with
        # --remote-debugging-port AND export HYDRA_CDP_ENDPOINT made the one
        # route that reaches walled content into a two-step manual setup.
        #
        # Only reached when no endpoint is configured, so an explicit setting is
        # never overridden, and only for the plain browser backends -- a run that
        # asked for patchright/camoufox asked for a specific identity and must
        # keep it. Loopback only, and the port must answer like a browser; see
        # `discover_local_cdp_endpoint`.
        if backend in ("chromium", "cdp") and not str(self.cdp_url or "").strip():
            discovered = discover_local_cdp_endpoint()
            if discovered:
                logger.info(
                    "attaching to the browser already running at %s -- no "
                    "HYDRA_CDP_ENDPOINT was needed", discovered,
                )
                self.cdp_url = discovered
                return "cdp"
        return backend

    def _record_fingerprint_application(
        self,
        *,
        backend: str,
        scripts_applied: bool,
        language_applied: bool,
    ) -> None:
        self._fingerprint_backend = backend
        self._fingerprint_scripts_applied = scripts_applied
        self._fingerprint_language_applied = language_applied

    def get_fingerprint_report(self) -> Dict[str, Any]:
        """Return a redaction-safe H5 report for the session fingerprint profile."""
        return self._fingerprint_profile.to_report(
            backend=self._fingerprint_backend,
            scripts_applied=self._fingerprint_scripts_applied,
            base_script_count=len(_STEALTH_SCRIPTS_BASE),
            fingerprint_script_count=len(build_stealth_scripts(self._session_seed)),
            languages_script_applied=self._fingerprint_language_applied,
        )

    def _tag_page_backend(self) -> None:
        if self.page is None:
            return
        try:
            setattr(self.page, "_hydra_browser_backend", self._fingerprint_backend)
        except Exception:
            pass
        # BOUND EVERY ACTUATOR ON THIS PAGE. `grep set_default_timeout` over this
        # package returned NOTHING, and H5's primitives (fill, press,
        # select_option, set_input_files, hover) pass no `timeout=` -- so each
        # inherited Playwright's 30-SECOND default. Navigation is bounded
        # (`goto` carries its own) and a whole tool call is bounded
        # (`step_timeout`), but one actuator inside a step could burn 30s of a
        # ~200s run. MEASURED on the C17c class, in the k=3 run that FAILED:
        # "select_option failed: Timeout 30000ms exceeded" against a control
        # whose panel was still collapsed -- a seventh of the budget spent
        # waiting for an element that could not become actionable, and the run
        # then hit max_steps_reached.
        #
        # Set as a PAGE DEFAULT rather than seven `timeout=` arguments because
        # this is Playwright's own mechanism and it covers every actuator,
        # including any added later. Threading an argument through seven call
        # sites would leave the eighth unbounded -- the exact "fixed here, not
        # there" shape this module already shows (nine other calls DO pass one).
        #
        # Navigation is deliberately NOT touched: `set_default_navigation_timeout`
        # stays unset so page-load behaviour is unchanged.
        try:
            self.page.set_default_timeout(_ACTUATOR_TIMEOUT_MS)
        except Exception:
            # Best-effort, like the tag above: a backend or double that cannot
            # take a timeout must not break the mount.
            pass

    async def _soft_bounded(self, awaitable: Any, what: str) -> None:
        """Await a launch ENHANCEMENT: bounded, and never fatal.

        P6 left these unbounded after f8b55c9 (`_configure_tls`, `add_init_script`
        x4+, `_connect_cdp`), and their internal ceilings can SUM past any single
        bound -- mechanically how live board C15 accumulated ~600s inside mount and
        reported steps=0. The outer mount watchdog (176fe25) is the backstop; this
        makes it a backstop rather than the only line of defence.

        Fail-soft as well as bounded, because these are stealth/TLS ENHANCEMENTS, not
        load-bearing: a wedged init script must leave a WORKING browser rather than
        kill an otherwise-healthy mount. That is already how the STEALTH_EVASION_JS
        block behaved ("base scripts only"); the surrounding awaits did not.
        """
        try:
            await asyncio.wait_for(
                awaitable, timeout=_browser_launch_timeout(self.config)
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Launch enhancement %s exceeded its bound; continuing without it.", what
            )
        except Exception as exc:  # noqa: BLE001 - an enhancement must never be fatal
            logger.debug("Launch enhancement %s unavailable (%s); continuing.", what, exc)

    async def _configure_tls_bounded(self, context: Any) -> None:
        """`_configure_tls`, bounded. It already returns early when unconfigured and
        has its own try/except -- but that catches EXCEPTIONS, not hangs, and its CDP
        round-trips are exactly what can wedge."""
        await self._soft_bounded(self._configure_tls(context), "configure_tls")

    async def _inject_stealth_scripts(self, locale: str) -> None:
        """Base + per-session fingerprint + languages + (opt-in) H5 evasion scripts.

        ONE bound for the WHOLE block, deliberately -- not one per script. Bounding
        each script individually makes the worst case n_scripts x timeout, which for a
        dozen scripts at a 60s ceiling is ~600s: strictly WORSE than the unbounded case
        this is meant to fix, and the same order of magnitude as the C15 mount hang
        itself. A single ceiling is invariant to script count.

        Individual failures stay soft (an enhancement must never kill a working mount),
        which is how the STEALTH_EVASION_JS block already behaved. Extracted from
        start() so it is testable without faking an entire Playwright launch; ordering
        and skip_scripts semantics are preserved exactly.
        """
        try:
            await asyncio.wait_for(
                self._inject_stealth_scripts_unbounded(locale),
                timeout=_browser_launch_timeout(self.config),
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Stealth script injection exceeded its %.0fs bound; continuing with a "
                "working browser and whatever scripts landed.",
                _browser_launch_timeout(self.config),
            )
        except Exception as exc:  # noqa: BLE001 - enhancements are never fatal
            logger.debug("Stealth script injection unavailable (%s); continuing.", exc)

    async def _inject_stealth_scripts_unbounded(self, locale: str) -> None:
        """The injection itself. Each script is exception-soft; the CALLER owns the
        single wall-clock bound."""
        # Same reason as _open_context_bounded: this block used to sit inside start()
        # after `assert self.context is not None`, and extracting it lost that
        # narrowing for mypy.
        assert self.context is not None
        async def _soft(awaitable: Any, what: str) -> None:
            try:
                await awaitable
            except asyncio.CancelledError:
                raise  # the caller's bound must be able to cut us
            except Exception as exc:  # noqa: BLE001
                logger.debug("Launch enhancement %s unavailable (%s); continuing.", what, exc)

        skip_scripts = getattr(self, "_skip_stealth_scripts", False)
        if not skip_scripts:
            for script in _STEALTH_SCRIPTS_BASE:
                await _soft(self.context.add_init_script(script), "stealth_base_script")
            # Per-session fingerprint scripts derived from the fixed session seed
            for script in build_stealth_scripts(self._session_seed):
                await _soft(self.context.add_init_script(script), "fingerprint_script")

        languages_script = (
            f"Object.defineProperty(navigator, 'languages', "
            f"{{get: () => ['{locale}', '{locale.split('-')[0]}']}});"
        )
        await _soft(self.context.add_init_script(languages_script), "languages_script")

        if getattr(self.config, "stealth_mode", False) and not skip_scripts:
            try:
                from .heads.head5_camouflage import STEALTH_EVASION_JS
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("Stealth evasion bundle unavailable (%s).", exc)
                return
            await _soft(self.context.add_init_script(STEALTH_EVASION_JS), "h5_evasion_bundle")
            logger.info("Stealth mode: applied H5 fingerprint-evasion bundle (chromium path).")

    async def _open_context_bounded(self, context_kwargs: Dict[str, Any]) -> Any:
        """``browser.new_context()`` on the CHROMIUM path, bounded.

        f8b55c9 bounded new_context()/new_page() on the camoufox branch only --
        precisely because they were observed to hang under the resource exhaustion
        the launch bound already guards. The chromium branch awaited them unbounded,
        and ``enclave.start()`` is itself awaited unbounded by the kernel
        (kernel.py:635), so nothing above caught it either.

        That path is now the DEFAULT: scoping the harness's blanket stealth_mode moved
        non-hostile mounts onto patchright (a patched Chromium), so every ordinary
        browser mount takes this route. An unbounded hang here is the "mount takes
        forever" class with no ceiling at all.
        """
        # Narrowed HERE, not just at the call site: extracting this into a helper moved
        # the calls away from start()'s `assert self.browser is not None`, so mypy
        # (which CI runs) lost the narrowing and the helper is now independently
        # callable. The assert belongs with the code that dereferences it.
        assert self.browser is not None
        return await asyncio.wait_for(
            self.browser.new_context(**context_kwargs),
            timeout=_browser_launch_timeout(self.config),
        )

    async def start(self, user_agent: Optional[str] = None, proxy: Optional[Dict[str, str]] = None, browserbase_project_id: Optional[str] = None) -> "Page":
        """Start the browser enclave.

        Backend selection order (evaluated once per ``start()`` call):

        1. **browserbase** — when ``browserbase_api_key`` is set or
           ``config.browser_backend == "browserbase"``.  Creates a remote
           Browserbase session and connects via CDP.
        2. **lightpanda** — when ``config.browser_backend == "lightpanda"``.
           Connects via ``connect_over_cdp`` to ``config.lightpanda_url``.
           Falls back to Chromium with a warning when ``lightpanda_url`` is
           not set.
        3. **cdp** — when ``config.browser_backend == "cdp"`` or when a
           ``cdp_url`` was supplied directly to the constructor.  Connects via
           ``connect_over_cdp`` to that URL.
        4. **patchright / camoufox** — when ``config.browser_backend`` is
           ``"patchright"`` or ``"camoufox"`` AND the respective package is
           importable.  Falls back to Chromium with a warning if the package
           is not installed.
        5. **chromium** (default) — launches a local Chromium instance with
           stealth args and per-session fingerprint randomisation.
        """
        # A second start() must not launch a second browser. Every backend path
        # below reassigns self.page and self.browser, so re-entering while one is
        # running ORPHANS it -- still alive, no longer referenced, never closed.
        # A closed page is not reusable and falls through to a real launch.
        running = getattr(self, "page", None)
        if running is not None:
            try:
                usable = not running.is_closed()
            except Exception:  # a page too broken to answer is not reusable
                usable = False
            if usable:
                logger.debug("Browser enclave already started; reusing the open page.")
                return running

        logger.info("Initializing Playwright browser enclave...")

        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Hydra needs the optional browser dependency for this target. Install it "
                "with `pip install 'hydra-aci[browser]'`, then run `hydra install-browser` "
                "(or `playwright install chromium`)."
            ) from exc
        self.playwright = await self._start_playwright_driver_with_retry(async_playwright)

        # ------------------------------------------------------------------
        # Determine effective backend from config + constructor overrides.
        # ------------------------------------------------------------------
        backend = self._resolve_configured_backend()

        # ------------------------------------------------------------------
        # Browserbase backend
        # ------------------------------------------------------------------
        if backend == "browserbase":
            logger.info("Initializing Browserbase remote session...")
            try:
                from browserbase import Browserbase
                bb = Browserbase(api_key=self.browserbase_api_key)
                bb_session = bb.sessions.create(project_id=browserbase_project_id)
                self.cdp_url = bb_session.connect_url
                logger.info(f"Browserbase session created successfully: {bb_session.id}")
            except ImportError:
                logger.error("Browserbase SDK not found. Please install it via 'pip install browserbase'.")
                raise
            self._record_fingerprint_application(
                backend="browserbase",
                scripts_applied=False,
                language_applied=False,
            )
            return await self._connect_cdp(self.cdp_url)

        # ------------------------------------------------------------------
        # Lightpanda backend
        # ------------------------------------------------------------------
        if backend == "lightpanda":
            lp_url = getattr(self.config, "lightpanda_url", None) or self.cdp_url
            if not lp_url:
                import sys
                if sys.platform == "win32":
                    raise ValueError(
                        "browser_backend='lightpanda' requires a remote Linux host or WSL2 endpoint. "
                        "Lightpanda does not run natively on Windows. Please provide a config.lightpanda_url "
                        "or use browser_backend='chromium'."
                    )
                raise ValueError(
                    "browser_backend='lightpanda' requested but config.lightpanda_url is not set."
                )
            else:
                logger.info(f"Connecting to Lightpanda CDP endpoint: {lp_url}")
                self._record_fingerprint_application(
                    backend="lightpanda",
                    scripts_applied=False,
                    language_applied=False,
                )
                return await self._connect_cdp(lp_url)

        # ------------------------------------------------------------------
        # Generic CDP backend (connect_over_cdp to an arbitrary endpoint)
        # ------------------------------------------------------------------
        if backend == "cdp":
            if not self.cdp_url:
                logger.warning(
                    "browser_backend='cdp' requested but no cdp_url / config.cdp_endpoint "
                    "was provided. Falling back to chromium."
                )
                backend = "chromium"
            else:
                logger.info(f"Connecting to remote CDP endpoint: {self.cdp_url}")
                self._record_fingerprint_application(
                    backend="cdp",
                    scripts_applied=False,
                    language_applied=False,
                )
                return await self._connect_cdp(self.cdp_url)

        # Choose a local-browser proxy exactly once so the browser, challenge
        # provider, and any fallback backend share one network identity.
        launch_proxy = cast(
            "Optional[ProxySettings]",
            proxy or self.config.pick_proxy(),
        )

        # ------------------------------------------------------------------
        # Patchright / Camoufox patched-browser backends (optional, graceful fallback)
        # ------------------------------------------------------------------
        if backend in ("patchright", "camoufox"):
            # Advanced anti-bot evasion backends (patched Chromium / engine-level
            # fingerprint spoofing) are a GATED capability — they require the same
            # single one-time authorization as captcha-solving / credential
            # injection. Without it, fall back to plain Chromium (no evasion).
            from .authorization import is_authorized, audit_capability_use
            if not is_authorized():
                logger.warning(
                    "browser_backend=%r is an advanced anti-bot evasion capability that "
                    "requires the one-time authorization (hydra-daemon --authorize / "
                    "HydraSDK.authorize() / HYDRA_AUTHORIZED_USE=1). Not authorized — "
                    "using plain Chromium instead.", backend,
                )
                backend = "chromium"
                self._record_fingerprint_application(
                    backend="chromium",
                    scripts_applied=True,
                    language_applied=True,
                )
            elif not _stealth_backend_available(backend):
                logger.warning(
                    "browser_backend=%r requested but the package is not installed "
                    "(pip install %s). Falling back to chromium+init-scripts.", backend, backend,
                )
                backend = "chromium"
                self._record_fingerprint_application(
                    backend="chromium",
                    scripts_applied=True,
                    language_applied=True,
                )
            elif backend == "patchright":
                # Drop-in: swap the Playwright instance for patchright's, which
                # removes CDP automation leaks natively. Reuse the chromium path.
                try:
                    patchright_starter = _load_patchright_starter()
                    # BOUNDED: this swap is the most-travelled path in the codebase
                    # (patchright is the default engine), and both awaits inside it
                    # were unbounded. The block is already exception-soft -- the
                    # `except Exception` below degrades to chromium -- and
                    # asyncio.TimeoutError IS an Exception, so bounding here reuses
                    # that existing fallback instead of adding a second mechanism.
                    await asyncio.wait_for(
                        self._start_patchright_driver(patchright_starter),
                        timeout=_browser_launch_timeout(self.config),
                    )
                    self._skip_stealth_scripts = True  # patchright patches natively
                    self._record_fingerprint_application(
                        backend="patchright",
                        scripts_applied=False,
                        language_applied=True,
                    )
                    audit_capability_use("evasion_backend:patchright")
                    logger.info("Patchright backend active (CDP-leak-free Chromium).")
                    backend = "chromium"  # reuse the chromium launch path below
                except Exception as exc:
                    logger.warning("Patchright init failed: %s — falling back to chromium.", exc)
                    self._skip_stealth_scripts = False
                    self._record_fingerprint_application(
                        backend="chromium",
                        scripts_applied=True,
                        language_applied=True,
                    )
                    backend = "chromium"
            elif backend == "camoufox":
                # Camoufox is a patched Firefox with engine-level fingerprint
                # spoofing and a distinct launch API — launch it directly and
                # return early (it does not use the Chromium path). Camoufox
                # manages its own fingerprint so we do NOT override UA/viewport.
                try:
                    from camoufox.async_api import AsyncCamoufox  # type: ignore[import-not-found]
                    camoufox_kwargs: Dict[str, Any] = {
                        "headless": self.config.headless,
                        "humanize": True,
                        "main_world_eval": True,
                    }
                    if getattr(self.config, "camoufox_disable_coop", False):
                        camoufox_kwargs["disable_coop"] = True
                        camoufox_kwargs["i_know_what_im_doing"] = True
                    try:
                        from camoufox.pkgman import INSTALL_DIR  # type: ignore[import-not-found]

                        executable = Path(INSTALL_DIR) / "camoufox.exe"
                        if executable.exists():
                            # Windows Store Python virtualizes LocalAppData;
                            # subprocesses need the resolved physical path.
                            camoufox_kwargs["executable_path"] = str(executable.resolve())
                    except Exception:
                        pass
                    if launch_proxy:
                        camoufox_kwargs["proxy"] = launch_proxy
                        camoufox_kwargs["geoip"] = True
                    self._camoufox_cm = AsyncCamoufox(**camoufox_kwargs)
                    # AsyncCamoufox.__aenter__ yields a Browser in this launch
                    # mode (a persistent-context config would yield a context).
                    # BOUND it: a stuck launch (resource exhaustion from a prior
                    # leaked camoufox on a long multi-mount run) must fail FAST
                    # into the chromium fallback, never hang the mount to the
                    # caller's 600s+ ceiling (the live board C24/C10/C25
                    # browser=False timeouts).
                    # self.config passed so the DECLARED knob
                    # (browser_launch_timeout_seconds) actually applies here too --
                    # the bare call read only the env var, which was the 60-vs-90
                    # split unified in 4cdbeb7.
                    _lt = _browser_launch_timeout(self.config)
                    # camoufox's __aenter__ is typed Browser | BrowserContext; in this
                    # branch it is the Browser. The prior `type: ignore[assignment]`
                    # did not cover wait_for's arg-type, so mypy still failed. Cast the
                    # awaitable instead of suppressing.
                    _camoufox_enter = cast(
                        "Awaitable[Browser]", self._camoufox_cm.__aenter__()
                    )
                    self.browser = await asyncio.wait_for(_camoufox_enter, timeout=_lt)
                    assert self.browser is not None
                    # new_context()/new_page() can also hang under the same
                    # resource exhaustion the launch bound guards against -- bound
                    # them too, so a stuck post-launch call fails fast into the
                    # chromium fallback rather than riding the caller's 600s ceiling.
                    self.context = await asyncio.wait_for(
                        self.browser.new_context(accept_downloads=True), timeout=_lt
                    )
                    assert self.context is not None
                    self.page = await asyncio.wait_for(
                        self.context.new_page(), timeout=_lt
                    )
                    self._tag_page_backend()
                    self.active_proxy = (
                        dict(cast(Dict[str, str], launch_proxy))
                        if launch_proxy
                        else None
                    )
                    self._skip_stealth_scripts = True
                    self._record_fingerprint_application(
                        backend="camoufox",
                        scripts_applied=False,
                        language_applied=False,
                    )
                    audit_capability_use("evasion_backend:camoufox")
                    logger.info("Camoufox backend active (engine-level fingerprint spoofing).")
                    assert self.page is not None
                    return self.page
                except Exception as exc:
                    logger.warning("Camoufox init failed: %s — falling back to chromium.", exc)
                    # Best-effort, BOUNDED reap of the partial context manager so a
                    # timed-out/failed launch does not LEAK its subprocess -- a
                    # leaked camoufox is what exhausts resources and makes the NEXT
                    # mount's launch hang, the root of the board-tail contention.
                    if self._camoufox_cm is not None:
                        try:
                            await asyncio.wait_for(
                                self._camoufox_cm.__aexit__(None, None, None),
                                timeout=_browser_close_timeout(),
                            )
                        except Exception:
                            pass
                    self._camoufox_cm = None
                    self._skip_stealth_scripts = False
                    self._record_fingerprint_application(
                        backend="chromium",
                        scripts_applied=True,
                        language_applied=True,
                    )
                    backend = "chromium"

        # ------------------------------------------------------------------
        # Chromium (local launch) — default and fallback
        # ------------------------------------------------------------------
        # Security note: --no-sandbox disables Chromium's primary renderer
        # isolation layer. On a normal host this meaningfully expands the
        # attack surface for malicious pages, so we omit it by default.
        # Inside a container or when running as root the OS-level sandbox is
        # unavailable anyway (kernel namespaces are not nested), so we re-add
        # it there. Detection via _is_in_container() covers the common cases;
        # callers may also set config.no_sandbox=True for explicit opt-in.
        no_sandbox = _is_in_container() or getattr(self.config, "no_sandbox", False)
        args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--disable-dev-shm-usage",
        ]
        if no_sandbox:
            args.append("--no-sandbox")

        # Randomized per-session settings
        viewport = self.config.pick_viewport()
        args.append(f"--window-size={viewport['width']},{viewport['height']}")

        # config.engine is a legacy Playwright browser-type selector
        # ("chromium", "firefox", "webkit").  For any value that maps to a
        # known CDP-only backend we normalise to "chromium" here so that the
        # Playwright launcher never receives an unsupported type string.
        engine_type = self.config.engine
        if engine_type not in ("chromium", "firefox", "webkit"):
            logger.debug(
                "config.engine=%r is not a Playwright browser type; using chromium.", engine_type
            )
            engine_type = "chromium"

        assert self.playwright is not None
        browser_type = getattr(self.playwright, engine_type, self.playwright.chromium)

        self.active_proxy = dict(cast(Dict[str, str], launch_proxy)) if launch_proxy else None
        launch_timeout = max(
            1.0, float(getattr(self.config, "browser_launch_timeout_seconds", 60.0))
        )
        profile_dir = _optional_config_str(self._profile_dir_override) or (
            _optional_config_str(getattr(self.config, "persistent_profile_dir", None))
        )
        try:
            if profile_dir:
                # Persistent profile: cookies and logged-in sessions survive between
                # runs, so the operator signs in ONCE and every later run is already
                # authenticated. launch_persistent_context returns the CONTEXT itself
                # -- there is no Browser object -- so self.browser stays None and
                # teardown closes the context instead (see stop()).
                Path(profile_dir).expanduser().mkdir(parents=True, exist_ok=True)
                self.persistent_context = await asyncio.wait_for(
                    browser_type.launch_persistent_context(
                        str(Path(profile_dir).expanduser()),
                        headless=self.config.headless,
                        args=args,
                        proxy=launch_proxy,
                        accept_downloads=True,
                    ),
                    timeout=launch_timeout,
                )
                logger.info(
                    "Browser enclave using PERSISTENT profile at %s "
                    "(logged-in sessions carry between runs)",
                    profile_dir,
                )
            else:
                self.browser = await asyncio.wait_for(
                    browser_type.launch(
                        headless=self.config.headless,
                        args=args,
                        proxy=launch_proxy,  # P3.3: proxy rotation support
                    ),
                    timeout=launch_timeout,
                )
        except asyncio.TimeoutError as exc:
            raise RuntimeError(
                f"Launching the local {engine_type} browser did not finish within "
                f"{launch_timeout:.0f}s -- the Chromium binary is likely missing. Run "
                "`hydra install-browser` (or `playwright install chromium`); raise the bound "
                "with HYDRA_BROWSER_LAUNCH_TIMEOUT=<seconds> if this machine is just slow."
            ) from exc
        except Exception as exc:
            raise RuntimeError(
                f"Failed to launch the local {engine_type} browser: {exc}. If this is a "
                "missing-binary error, run `hydra install-browser` (or `playwright install "
                "chromium`)."
            ) from exc

        ua = user_agent or self.config.pick_user_agent()
        locale = self.config.pick_locale()
        timezone = self.config.pick_timezone()

        context_kwargs: Dict[str, Any] = {
            "user_agent": ua,
            "viewport": viewport,
            "locale": locale,
            "timezone_id": timezone,
            "accept_downloads": True,
        }

        if self.persistent_context is not None:
            # A persistent profile IS the context -- reusing it is the whole point
            # (a fresh context would start signed out again).
            self.context = self.persistent_context
        else:
            assert self.browser is not None
            self.context = await self._open_context_bounded(context_kwargs)
        assert self.context is not None

        # Recomputed here (not returned from the helper) because the fingerprint
        # record below reports whether the stealth scripts were applied.
        skip_scripts = getattr(self, "_skip_stealth_scripts", False)
        await self._configure_tls_bounded(self.context)
        await self._inject_stealth_scripts(locale)

        if self._fingerprint_backend != "patchright":
            self._record_fingerprint_application(
                backend=backend,
                scripts_applied=not skip_scripts,
                language_applied=True,
            )

        # Bounded for the same reason as the context above.
        self.page = await asyncio.wait_for(
            self.context.new_page(), timeout=_browser_launch_timeout(self.config)
        )
        self._tag_page_backend()
        logger.info(
            "Browser enclave started (viewport=%dx%d, locale=%s, tz=%s, profile_id=%s).",
            viewport["width"], viewport["height"], locale, timezone,
            self._fingerprint_profile.profile_id()[:12],
        )
        assert self.page is not None
        return self.page

    @staticmethod
    async def _start_playwright_driver_with_retry(starter: Any) -> Any:
        """Start the Playwright driver, retrying ONCE on a transient start failure.

        This call used to be bare (``await async_playwright().start()``), so when the
        node driver failed to come up the whole mount died and the run reported
        ``steps=0, trace=[]`` -- every scrap of progress lost.

        Live on board5 (keyless), ``Connection.init: Connection closed while reading
        from the driver`` -- raised from ``playwright/_impl/_connection.py``, i.e. driver
        START-UP, not an in-flight page op -- zeroed ELEVEN consecutive classes (C16
        C17a C17b C17d C18 C19 C20 C22 C23 C24 C25), and recurred on C25 inside a
        4-class tail batch. Those same classes pass individually; C25 later passed with
        6 steps.

        Fixing the SYMPTOM here is deliberate. Three root-cause hypotheses were measured
        and disproved: heavy-class resource exhaustion (the Kimi board ran C10+C11 back
        to back with zero deaths), a driver-process leak (6 sequential real launches,
        node.exe stayed at 0), and anti-bot-block poisoning (C18 blocked, driver healthy
        afterwards). It does not reproduce on demand, and a fresh ``async_playwright()``
        instance recovers it -- so one bounded retry buys back up to eleven classes per
        board without pretending to know why the driver died.

        Bounded at two attempts and never silent: a persistent failure re-raises the
        ORIGINAL error, because a browser that genuinely cannot start must not be
        papered over.
        """
        try:
            return await starter().start()
        except Exception as exc:  # noqa: BLE001 - re-raised below if the retry also fails
            logger.warning(
                "Playwright driver failed to start (%s: %s) -- retrying once with a "
                "fresh driver instance.", type(exc).__name__, str(exc)[:160],
            )
        # Brief pause so a half-torn-down driver process finishes exiting before the
        # replacement claims its pipe.
        await asyncio.sleep(1.0)
        return await starter().start()

    async def _start_patchright_driver(self, starter: Any) -> None:
        """Stop the vanilla Playwright driver and start patchright's in its place.

        Extracted so the swap can be bounded as ONE unit (the a59d926 lesson: one
        ceiling, not one per await) and tested without a real driver. The optional
        import is resolved before this destructive unit begins so a disappearing
        package cannot stop the working vanilla driver. Patchright is a drop-in fork
        with an API-identical but nominally distinct Playwright type.
        """
        assert self.playwright is not None
        await self.playwright.stop()
        self.playwright = await starter().start()  # type: ignore[assignment]

    async def _connect_cdp(self, cdp_url: str) -> "Page":
        """Bounded wrapper around :meth:`_connect_cdp_impl`.

        ONE ceiling for the whole connect, not one per await -- per-await bounds make
        the worst case n_awaits x timeout, the amplification corrected in a59d926.

        `connect_over_cdp` is a REMOTE WebSocket connect, the most hang-prone call in
        the launch path, and the impl also awaits new_context()/new_page(); all three
        were unbounded. P6 named this alongside _configure_tls/add_init_script and it
        was the one item I wrongly reported as already closed.

        A timeout RAISES rather than degrading: all three call sites (browserbase,
        lightpanda, cdp) are terminal -- ``return await self._connect_cdp(...)`` with no
        fallback after them -- so silently continuing would leave the caller with no
        browser and no explanation. The outer mount watchdog would catch the hang at
        240s, but failing here names the endpoint and the knob.
        """
        budget = _browser_launch_timeout(self.config)
        if budget <= 0:
            return await self._connect_cdp_impl(cdp_url)
        try:
            return await asyncio.wait_for(
                self._connect_cdp_impl(cdp_url), timeout=budget
            )
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"CDP connect to {cdp_url} timed out after {budget:.0f}s "
                "(launch bound). The endpoint is unreachable or wedged; check it is "
                "listening, or raise HYDRA_BROWSER_LAUNCH_TIMEOUT if the host is "
                "genuinely that slow."
            ) from None

    async def _connect_cdp_impl(self, cdp_url: str) -> "Page":
        """Connect to an existing browser via CDP and return the active page.

        Shared by the lightpanda, cdp, and browserbase backends.  Sets
        ``self.is_cdp_connection = True`` so that :meth:`close` knows not to
        call ``browser.close()`` on a remote session.

        Parameters
        ----------
        cdp_url:
            WebSocket (or HTTP) CDP endpoint to connect to.

        Returns
        -------
        Page
            The first existing page in the first context, or a freshly created
            page if none exists yet.
        """
        self.is_cdp_connection = True
        assert self.playwright is not None
        try:
            self.browser = await self.playwright.chromium.connect_over_cdp(cdp_url)
        except Exception as exc:
            logger.error(f"Failed to connect to CDP endpoint {cdp_url}: {exc}")
            raise
        assert self.browser is not None
        contexts = self.browser.contexts
        if contexts:
            self.context = contexts[0]
            pages = self.context.pages
            self.page = pages[0] if pages else await self.context.new_page()
        else:
            self.context = await self.browser.new_context()
            self.page = await self.context.new_page()
        self._tag_page_backend()
        logger.info(f"Connected to remote browser via CDP ({cdp_url}) successfully.")
        assert self.page is not None
        return self.page

    async def check_navigation_allowed(self, url: str) -> bool:
        """Check whether navigating to *url* is permitted by compliance policy.

        On the first call this method lazily constructs and caches a
        :class:`hydra_aci.compliance.RobotsPolicy` and a
        :class:`hydra_aci.compliance.RateLimiter` from the active config so the
        objects are reused across calls for the lifetime of this enclave.

        The method:
        1. Awaits ``rate_limiter.acquire(domain)`` (may sleep if the bucket is
           empty).
        2. Returns ``robots_policy.allowed(url)`` — ``True`` means proceed,
           ``False`` means the path is disallowed by robots.txt.

        Defaults to ``True`` (allow) if the compliance module is unavailable or
        if any config attributes are missing.

        Parameters
        ----------
        url:
            The fully-qualified URL to be navigated to.

        Returns
        -------
        bool
            ``True`` if navigation is allowed, ``False`` otherwise.
        """
        # Derive domain from the URL for rate-limiting keying.
        try:
            domain = urllib.parse.urlparse(url).netloc
        except Exception:
            domain = url

        # Lazily initialise compliance objects on first call.
        if self._robots_policy is None or self._rate_limiter is None:
            try:
                from hydra_aci.compliance import RobotsPolicy, RateLimiter

                # False, matching `HydraConfig.respect_robots`. With True here a
                # config lacking the attribute made this method REFUSE the
                # navigation outright (verified live on a LinkedIn URL), so a site
                # failed for policy because of an absent field rather than any
                # operator decision. Opting in still works via the flag or
                # HYDRA_RESPECT_ROBOTS=1.
                respect = getattr(self.config, "respect_robots", False)
                user_agent = getattr(self.config, "default_user_agent", None) or "HydraACI"
                rate_rps = getattr(self.config, "rate_limit_rps", 1.0)
                per_domain = getattr(self.config, "rate_limit_per_domain", True)

                self._robots_policy = RobotsPolicy(respect=respect, user_agent=user_agent)
                self._rate_limiter = RateLimiter(rate_per_sec=rate_rps, per_domain=per_domain)
                logger.debug(
                    "Compliance objects initialised (respect_robots=%s, rps=%s, per_domain=%s)",
                    respect, rate_rps, per_domain,
                )
            except Exception as exc:
                logger.warning(
                    "Could not initialise compliance objects: %s — defaulting to allow",
                    exc,
                )
                return True

        # Acquire a rate-limit token before the navigation.
        try:
            await self._rate_limiter.acquire(domain)
        except Exception as exc:
            logger.warning("Rate limiter acquire failed for %r: %s — proceeding", domain, exc)

        # Check robots.txt policy.
        try:
            allowed: bool = await self._robots_policy.allowed(url)
        except EgressDenied:
            # A private/loopback/metadata block is an SSRF-relevant security
            # signal and must NOT be silently downgraded to "allow" -- surface
            # it so the caller can report it accurately (see sdk._launch).
            raise
        except Exception as exc:
            logger.warning("Robots policy check failed for %r: %s — defaulting to allow", url, exc)
            return True

        if not allowed:
            logger.info("Navigation to %r disallowed by robots.txt policy", url)
        return allowed

    async def _configure_tls(self, context) -> None:
        if not self.config.tls_ja4_fingerprint:
            return
        logger.info(f"Configuring TLS fingerprint (JA4={self.config.tls_ja4_fingerprint})...")
        try:
            cdp = await context.new_cdp_session(context.pages[0] if context.pages else await context.new_page())
            tls_version = self.config.tls_client_hello_version
            cipher_suites = self.config.tls_cipher_suites
            await cdp.send("Security.enable")
            if cipher_suites:
                logger.debug(f"TLS cipher suites configured: {len(cipher_suites)} suites")
            logger.warning(
                "Full JA4 fingerprint emulation is not natively supported by Playwright. "
                "TLS client hello version=%d applied via CDP; cipher suite and extension "
                "ordering require a lower-level TLS proxy for complete JA4 matching.",
                tls_version,
            )
        except Exception as e:
            logger.warning(f"TLS fingerprint configuration partially failed: {e}")

    async def get_cdp_session(self):
        """Retrieves or creates a direct CDP session."""
        if not self._cdp_session:
            self._cdp_session = await self.page.context.new_cdp_session(self.page)
        return self._cdp_session

    async def close(self):
        """Tears down all Playwright resources with proper try/finally chain."""
        logger.info("Stopping browser enclave...")
        # P3.4 diagnostic: capture WHICH call site tore the enclave down. The
        # heavy-SPA (kayak) repro reports enclave.page is None post-mount, yet a
        # static read found no path that closes a page on a SUCCESSFUL mount --
        # so log the caller stack (DEBUG-only, zero cost when DEBUG is off) to
        # identify the firing site LIVE before any teardown fix is designed
        # (the plan's P3.4: instrument, don't guess). Instrumenting close()
        # itself captures every caller (incl. the sdk.py close sites) via stack.
        if logger.isEnabledFor(logging.DEBUG):
            import traceback as _tb
            logger.debug(
                "enclave.close() teardown triggered by:\n%s",
                "".join(_tb.format_stack(limit=8)[:-1]),
            )
        try:
            # Each close is BOUNDED: a hanging close must not hang teardown and
            # leak an un-reaped browser subprocess (the leak that exhausts
            # resources for the next mount). A timed-out close is logged and
            # skipped; the finally block still runs.
            _ct = _browser_close_timeout()
            if self._cdp_session:
                try:
                    # A wedged CDP session's detach() can HANG (not raise), so it
                    # must be bounded like every other teardown close -- otherwise
                    # it re-opens the exact leak the bounding was meant to close.
                    await asyncio.wait_for(self._cdp_session.detach(), timeout=_ct)
                except Exception:
                    pass
                self._cdp_session = None
            if self.context:
                try:
                    await asyncio.wait_for(self.context.close(), timeout=_ct)
                except Exception as e:
                    logger.warning(f"Error closing context: {e}")
            if self._camoufox_cm is not None:
                # Camoufox owns the browser lifecycle via its context manager.
                try:
                    await asyncio.wait_for(
                        self._camoufox_cm.__aexit__(None, None, None), timeout=_ct
                    )
                except Exception as e:
                    logger.warning(f"Error closing Camoufox: {e}")
                self._camoufox_cm = None
            elif self.persistent_context is not None:
                # No Browser object exists for a persistent profile -- closing the
                # context is what flushes cookies to disk, which is exactly what
                # must survive to the next run.
                try:
                    await asyncio.wait_for(self.persistent_context.close(), timeout=_ct)
                except Exception as e:
                    logger.warning(f"Error closing persistent profile context: {e}")
                self.persistent_context = None
            elif self.browser and not self.is_cdp_connection:
                try:
                    await asyncio.wait_for(self.browser.close(), timeout=_ct)
                except Exception as e:
                    logger.warning(f"Error closing browser: {e}")
        finally:
            if self.playwright:
                try:
                    await asyncio.wait_for(self.playwright.stop(), timeout=_ct)
                except Exception:
                    pass
            self.is_cdp_connection = False
            logger.info("Browser enclave stopped.")
