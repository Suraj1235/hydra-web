"""Head 5 -- camouflage: the ONLY seam through which anything touches the page.

Responsible for
---------------
* Every physical interaction: typing with human timing and typo/correction
  behaviour (``human_type``), Bezier+Perlin pointer paths, clicks with a
  human-plausible mousedown-to-mouseup hold (``_CLICK_HOLD_MS``), drags,
  scrolls, key presses, ``select_option``, file inputs, hovers, and navigation
  under a NAMED bound (``_NAV_GOTO_TIMEOUT_MS``, 45s -- Playwright's silent 30s
  default is an unmeasurable ceiling).
* Locating a target adaptively (``adaptive_locate``): the main document first,
  then a CAPPED sweep of at most ``MAX_FRAMES_SEARCHED`` child frames, run only
  after the main document has already missed.
* The additive JS fingerprint-evasion bundle (``STEALTH_EVASION_JS``), installed
  via ``page.add_init_script`` before navigation and ENGAGED ONLY on operator
  opt-in (``config.stealth_mode``). Off by default; a no-op returning ``False``.
* EGRESS ENFORCEMENT INSIDE THE BROWSER (``_install_egress_guard``): a
  ``page.route('**/*')`` handler that runs every outbound sub-resource URL past
  the ``EgressPolicy`` and aborts a denial, plus a background peer-verification
  check on observed responses.
* Handing out a governed page view (``govern_page_actions`` -> ``_H5PageView``)
  so a caller that needs "a page" gets one whose mutating members are routed
  back through this head, and whose unknown direct mutators raise instead.
* ``FingerprintProfile``: the PYTHON-SIDE MIRROR of the values
  ``hydra_aci.enclave`` injects, used for reporting and cross-checking.

Deliberately NOT
----------------
* It does not choose the browser's identity. User agent, viewport, locale and
  timezone are picked in ``config.py`` and applied by ``enclave.py``; nothing
  here sets them. The single UA write in this module applies material that came
  back with a solved challenge.
* It does not decide WHAT to do -- it has no goal, no plan, no verification. It
  receives a target and performs the motion.
* It does not detect or classify challenges (Head 7) and does not store secrets
  (Head 6); it performs the DOM writes those heads intend, and only those.
* A sub-resource egress denial is NOT automatically fatal:
  ``_UNREACHABLE_SUBRESOURCE_REASONS`` (a DNS failure, a malformed URL) means
  the request never left the machine and no policy boundary was crossed. Every
  OTHER reason means the host RESOLVED somewhere it must not go -- that is the
  SSRF signal and stays fatal. A denied Optimizely beacon once made a
  200-serving page unreachable.

The invariant a maintainer would otherwise break
------------------------------------------------
Not every input accepts a character stream. ``NATIVE_VALUE_INPUT_TYPES``
(date/time/month/week/range/color and friends) are owned by a native widget:
typing "2026-09-01" key-by-key into ``<input type=date>`` produced
``0001-02-06``, ``range`` "75" produced ``50``, ``color`` "#ff0000" produced
``#000000`` -- and ALL THREE REPORTED SUCCESS. That is the silent-wrongness
class this head exists to avoid. The set deliberately EXCLUDES every text-ish
type (text/email/password/search/tel/url); a text-ish type sliding into it is
the one way this branch regresses.

Secondary invariant: ``_FAST_FILL_THRESHOLD`` switches long non-secret text to
a one-shot ``fill``. Secrets stay key-by-key at ANY length -- the Head 6
injection path depends on it.

MASTERGUIDE drift
-----------------
MASTERGUIDE section 12 says Head 5 "owns the browser's observable identity --
UA, viewport, locale, timezone, TLS fingerprint". It does not: those live in
``config.py``/``enclave.py``, and no TLS-layer fingerprint is controlled
anywhere in this module. Section 12's "honest identification first" UA-
escalation policy is likewise the egress layer's, not this head's. What Head 5
owns is the JS-visible fingerprint bundle (opt-in) and the physical realism of
interaction.
"""

import asyncio
import hashlib
import inspect
import ipaddress
import json
import random
import math
import logging
from collections.abc import Mapping
from typing import Tuple, List, Optional, Dict, Any, TYPE_CHECKING
from urllib.parse import urlsplit

from ..egress import (
    EgressDecision,
    EgressDenied,
    EgressIndeterminate,
    EgressPolicy,
    EgressReason,
)

if TYPE_CHECKING:
    from .head6_vault import InjectionDescriptor, SecurityVault

logger = logging.getLogger("hydra_aci.heads.head5")

# Explicit, named navigation bound for page.goto (P1.5). Playwright's default is
# a SILENT 30s that on a heavy page is uninstrumented worst-case wait; naming it
# makes the ceiling observable and configurable. Slightly above 30s so a
# legitimately-slow heavy page still loads, but never silently unbounded.
_NAV_GOTO_TIMEOUT_MS = 45000


#: HTML input types whose value is owned by a NATIVE WIDGET rather than by a
#: text box: there is no character stream to type. A ``<input type=date>`` is
#: three focus-able segments and the '-' in an ISO string re-targets the
#: segment, so key-by-key typing of "2026-09-01" writes garbage; range and
#: colour accept no keystrokes at all. Measured live in real Chromium through
#: ``ActionExecutor._fill_resolved_element`` before this branch existed:
#:     date  '2026-09-01' -> '0001-02-06'   (reported success)
#:     range '75'         -> '50'           (reported success)
#:     color '#ff0000'    -> '#000000'      (reported success)
#: Deliberately EXCLUDES every text-ish type (text/email/password/search/tel/
#: url) so ordinary form fields keep going through H5's typing policy -- a
#: text-ish type sliding in here is the one way this branch could regress.
NATIVE_VALUE_INPUT_TYPES = frozenset(
    {"date", "time", "month", "week", "datetime-local", "number", "range", "color"}
)


#: Sub-resource egress denials that are NOT evidence of an attack, and so must not
#: fail the whole navigation. Both mean the request never left the machine and no
#: policy boundary was crossed: the host did not resolve, or the URL was not a URL.
#: Every OTHER `EgressReason` means the host RESOLVED to somewhere it must not go
#: (or the boundary itself was violated) -- that is the SSRF signal and stays fatal.
#: MEASURED: an Optimizely beacon denied `dns_failure` made a 200-serving page
#: unreachable, while `evaluate` returned allowed_public for the page itself.
_UNREACHABLE_SUBRESOURCE_REASONS = frozenset(
    {EgressReason.DNS_FAILURE, EgressReason.INVALID_URL}
)


def _denial_is_a_sinkhole(decision: Any) -> bool:
    """True when a BLOCKED_ADDRESS denial names ONLY the unspecified address.

    NXDOMAIN is not how ad-blocking actually answers. Pi-hole in its default NULL
    mode, AdGuard Home, NextDNS and modern hosts-files return **0.0.0.0 / ::**
    for a blocked tracker, and `ipaddress` reports the unspecified address as
    `is_private`, so `EgressPolicy` classifies it BLOCKED_ADDRESS. Treating that
    as an SSRF signal left every page carrying a blocked tracker unreachable on
    exactly the machines most likely to be blocking trackers -- the DNS_FAILURE
    carve-out above only covers a resolver that answers NXDOMAIN.

    WHY THIS DOES NOT WEAKEN THE BOUNDARY. The SSRF signal means "this host
    resolved to somewhere it must not go" -- its content is that an internal
    service was REACHABLE. The unspecified address is not a destination anything
    can serve from; it is the resolver's way of saying "no address". So a denial
    naming only it carries none of that evidence.

    Deliberately strict, because failing closed is the cheap error here:
      * loopback, private, CGNAT and link-local metadata all name real reachable
        destinations and stay fatal;
      * a MIXED answer stays fatal -- one real internal address is enough, and
        laundering it behind a sinkhole entry would be the masking bug again;
      * NO recorded addresses stays fatal -- absence of evidence is not evidence
        of a sinkhole.
    """
    if getattr(decision, "reason", None) is not EgressReason.BLOCKED_ADDRESS:
        return False
    addresses = tuple(getattr(decision, "resolved_addresses", ()) or ())
    if not addresses:
        return False
    for address in addresses:
        try:
            if not ipaddress.ip_address(str(address).strip()).is_unspecified:
                return False
        except ValueError:
            return False
    return True

#: Named bound for the frame sweep in :meth:`BiometricCamouflage.adaptive_locate`.
#: An ad-heavy page can carry dozens of frames and each search is a round-trip
#: into a separate document, so the sweep is capped rather than exhaustive. It
#: runs ONLY after the main document has already missed.
MAX_FRAMES_SEARCHED = 8

_LOCATOR_FACTORIES = {
    "filter",
    "get_by_alt_text",
    "get_by_label",
    "get_by_placeholder",
    "get_by_role",
    "get_by_test_id",
    "get_by_text",
    "get_by_title",
    "locator",
    "nth",
}
_BROWSER_MUTATORS = {
    "blur",
    "check",
    "clear",
    "click",
    "dblclick",
    "dispatch_event",
    "drag_to",
    "fill",
    "focus",
    "hover",
    "press",
    "select_option",
    "set_checked",
    "set_input_files",
    "tap",
    "type",
    "uncheck",
}


class _H5MouseView:
    """Expose only H5-governed mouse movement and clicks to a page driver."""

    def __init__(self, camouflage: Any, page: Any) -> None:
        self._camouflage = camouflage
        self._page = page

    async def move(self, x: float, y: float, **_kwargs: Any) -> None:
        await self._camouflage.human_move_pointer(self._page, x, y)

    async def click(self, x: float, y: float, **_kwargs: Any) -> None:
        await self._camouflage.human_mouse_click_at(self._page, x, y)

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(f"mouse.{name} is not exposed outside Head 5")


class _H5LocatorView:
    """Read-through locator view whose state changes are owned by Head 5."""

    def __init__(self, camouflage: Any, page: Any, target: Any) -> None:
        self._camouflage = camouflage
        self._page = page
        self._target = target

    def _wrap(self, target: Any) -> "_H5LocatorView":
        return _H5LocatorView(self._camouflage, self._page, target)

    async def click(self, **_kwargs: Any) -> None:
        await self._camouflage.human_click_locator(
            self._page, self._target, target_name=""
        )

    async def fill(self, value: str, **_kwargs: Any) -> None:
        await self._camouflage.human_fill_locator(self._target, value)

    async def type(self, value: str, **_kwargs: Any) -> None:
        await self._camouflage.human_fill_locator(self._target, value)

    async def press(self, key: str, **_kwargs: Any) -> None:
        await self._camouflage.human_press_locator(self._target, key)

    async def select_option(self, value: Any = None, **kwargs: Any) -> Any:
        return await self._camouflage.human_select_locator(
            self._target, value, **kwargs
        )

    async def set_input_files(self, paths: Any, **_kwargs: Any) -> None:
        await self._camouflage.human_set_input_files_locator(self._target, paths)

    async def hover(self, **_kwargs: Any) -> None:
        await self._camouflage.human_hover(
            self._page, element=self._target
        )

    def __getattr__(self, name: str) -> Any:
        if name in _BROWSER_MUTATORS:
            raise AttributeError(f"locator.{name} is not exposed outside Head 5")
        value = getattr(self._target, name)
        if name in {"first", "last"}:
            return self._wrap(value)
        if name in _LOCATOR_FACTORIES and callable(value):
            def locate(*args: Any, **kwargs: Any) -> "_H5LocatorView":
                return self._wrap(value(*args, **kwargs))

            return locate
        return value


class _H5PageView:
    """Read-through page view used by local challenge drivers.

    Locator and mouse mutations are routed back into the owning camouflage
    instance. Unknown direct page mutators fail closed instead of escaping H5.
    """

    def __init__(self, camouflage: Any, page: Any) -> None:
        self._camouflage = camouflage
        self._page = page
        self.mouse = _H5MouseView(camouflage, page)

    def frame_locator(self, selector: str) -> _H5LocatorView:
        return _H5LocatorView(
            self._camouflage, self._page, self._page.frame_locator(selector)
        )

    def locator(self, selector: str, **kwargs: Any) -> _H5LocatorView:
        return _H5LocatorView(
            self._camouflage,
            self._page,
            self._page.locator(selector, **kwargs),
        )

    def __getattr__(self, name: str) -> Any:
        if name in _BROWSER_MUTATORS:
            raise AttributeError(f"page.{name} is not exposed outside Head 5")
        if name in {"keyboard", "touchscreen"}:
            raise AttributeError(f"page.{name} is not exposed outside Head 5")
        value = getattr(self._page, name)
        if name.startswith("get_by_") and callable(value):
            def locate(*args: Any, **kwargs: Any) -> _H5LocatorView:
                return _H5LocatorView(
                    self._camouflage,
                    self._page,
                    value(*args, **kwargs),
                )

            return locate
        return value


# ---------------------------------------------------------------------------
# Head-5 fingerprint-evasion bundle (operator opt-in).
#
# This is the *additive* JS-fingerprint layer applied on top of whatever the
# runtime backend already does. It is installed via ``page.add_init_script``
# BEFORE navigation and is ENGAGED ONLY when the operator has opted in
# (``config.stealth_mode is True``). The values below are spoofed to a
# realistic, internally-consistent desktop-Chrome-on-Intel profile.
#
# These evasions are original reimplementations of well-known public
# anti-detection techniques (the puppeteer-extra-stealth evasion family) --
# written from scratch here, not copied from any licensed source.
# ---------------------------------------------------------------------------

#: WebGL UNMASKED_VENDOR_WEBGL(37445) spoof value.
STEALTH_WEBGL_VENDOR = "Google Inc. (Intel)"
#: WebGL UNMASKED_RENDERER_WEBGL(37446) spoof value (realistic Intel/ANGLE pair).
STEALTH_WEBGL_RENDERER = (
    "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"
)
#: navigator.hardwareConcurrency spoof (>= 4, realistic desktop core count).
STEALTH_HARDWARE_CONCURRENCY = 8
#: navigator.deviceMemory spoof (>= 8 GiB).
STEALTH_DEVICE_MEMORY = 8
#: navigator.vendor spoof.
STEALTH_VENDOR = "Google Inc."
#: navigator.languages spoof.
STEALTH_LANGUAGES = ["en-US", "en"]


def _build_stealth_evasion_js() -> str:
    """Assemble the single init-script string for the H5 evasion bundle.

    Kept as a builder (rather than a raw f-string literal) so the spoof
    values above are the single source of truth and are interpolated in one
    place -- the tests import the same Python constants and assert the live
    browser reports exactly them.
    """
    languages_json = json.dumps(STEALTH_LANGUAGES)
    return (
        """
(() => {
  const def = (obj, prop, getter) => {
    try { Object.defineProperty(obj, prop, { get: getter, configurable: true }); }
    catch (e) {}
  };

  // toString disguise (adapted from OpenCLI src/browser/stealth.ts, Apache-2.0):
  // fingerprinters detect a patched native method by calling fn.toString() (or
  // Function.prototype.toString.call(fn)) and finding our JS source instead of
  // "[native code]". Patch Function.prototype.toString ONCE with a WeakMap
  // lookup so every function we register via _disguise reports the native
  // string -- and only those; all other functions are unaffected.
  const _origToString = Function.prototype.toString;
  const _disguised = new WeakMap();
  try {
    Object.defineProperty(Function.prototype, 'toString', {
      value: function () {
        const override = _disguised.get(this);
        return override !== undefined ? override : _origToString.call(this);
      },
      writable: true, configurable: true,
    });
  } catch (e) {}
  const _disguise = (fn, name) => {
    try {
      _disguised.set(fn, 'function ' + name + '() { [native code] }');
      Object.defineProperty(fn, 'name', { value: name, configurable: true });
    } catch (e) {}
    return fn;
  };

  // (1) navigator.webdriver -> false
  //     Real Chrome returns the boolean `false`, NOT `undefined`. Returning
  //     `undefined` (a deleted property) is itself a detection signal advanced
  //     fingerprinters check for, so mirror real Chrome exactly.
  //     (technique adapted from OpenCLI src/browser/stealth.ts, Apache-2.0)
  def(navigator, 'webdriver', () => false);

  // (2) realistic window.chrome (app / csi / loadTimes / runtime)
  try {
    if (!window.chrome) { window.chrome = {}; }
    const chrome = window.chrome;
    if (!chrome.app) {
      chrome.app = {
        isInstalled: false,
        InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' },
        RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' },
        getDetails: function () { return null; },
        getIsInstalled: function () { return false; },
      };
    }
    if (typeof chrome.csi !== 'function') {
      chrome.csi = function () {
        return { onloadT: Date.now(), startE: Date.now(), pageT: 0, tran: 15 };
      };
    }
    if (typeof chrome.loadTimes !== 'function') {
      chrome.loadTimes = function () {
        const t = Date.now() / 1000;
        return {
          requestTime: t, startLoadTime: t, commitLoadTime: t,
          finishDocumentLoadTime: t, finishLoadTime: t, firstPaintTime: t,
          firstPaintAfterLoadTime: 0, navigationType: 'Other',
          wasFetchedViaSpdy: false, wasNpnNegotiated: false,
          npnNegotiatedProtocol: 'unknown', wasAlternateProtocolAvailable: false,
          connectionInfo: 'unknown',
        };
      };
    }
    if (!chrome.runtime) {
      chrome.runtime = {
        OnInstalledReason: { CHROME_UPDATE: 'chrome_update', INSTALL: 'install', SHARED_MODULE_UPDATE: 'shared_module_update', UPDATE: 'update' },
        OnRestartRequiredReason: { APP_UPDATE: 'app_update', OS_UPDATE: 'os_update', PERIODIC: 'periodic' },
        PlatformArch: { ARM: 'arm', ARM64: 'arm64', MIPS: 'mips', MIPS64: 'mips64', X86_32: 'x86-32', X86_64: 'x86-64' },
        PlatformNaclArch: { ARM: 'arm', MIPS: 'mips', MIPS64: 'mips64', X86_32: 'x86-32', X86_64: 'x86-64' },
        PlatformOs: { ANDROID: 'android', CROS: 'cros', LINUX: 'linux', MAC: 'mac', OPENBSD: 'openbsd', WIN: 'win' },
        RequestUpdateCheckStatus: { NO_UPDATE: 'no_update', THROTTLED: 'throttled', UPDATE_AVAILABLE: 'update_available' },
        connect: function () { return { onDisconnect: { addListener: function () {} }, onMessage: { addListener: function () {} }, postMessage: function () {}, disconnect: function () {} }; },
        sendMessage: function () {},
      };
    }
  } catch (e) {}

  // (3) navigator.plugins + navigator.mimeTypes (Chrome PDF-viewer set)
  try {
    const mkPlugin = (name, filename, description) => ({
      name: name, filename: filename, description: description, length: 1,
      item: function () { return null; }, namedItem: function () { return null; },
    });
    const plugins = [
      mkPlugin('PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
      mkPlugin('Chrome PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
      mkPlugin('Chromium PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
      mkPlugin('Microsoft Edge PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
      mkPlugin('WebKit built-in PDF', 'internal-pdf-viewer', 'Portable Document Format'),
    ];
    plugins.item = function (i) { return this[i] || null; };
    plugins.namedItem = function (n) { return this.find((p) => p.name === n) || null; };
    plugins.refresh = function () {};
    def(navigator, 'plugins', () => plugins);

    const mimeTypes = [
      { type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format' },
      { type: 'text/pdf', suffixes: 'pdf', description: 'Portable Document Format' },
    ];
    mimeTypes.item = function (i) { return this[i] || null; };
    mimeTypes.namedItem = function (n) { return this.find((m) => m.type === n) || null; };
    def(navigator, 'mimeTypes', () => mimeTypes);
  } catch (e) {}

  // (4) navigator.languages
  def(navigator, 'languages', () => __HYDRA_LANGUAGES__);

  // (5) navigator.permissions.query consistency (notifications -> 'prompt', never throwing)
  try {
    if (navigator.permissions && navigator.permissions.query) {
      const originalQuery = navigator.permissions.query.bind(navigator.permissions);
      navigator.permissions.query = _disguise(function (parameters) {
        if (parameters && parameters.name === 'notifications') {
          return Promise.resolve({ state: 'prompt', onchange: null });
        }
        try { return originalQuery(parameters); }
        catch (e) { return Promise.resolve({ state: 'prompt', onchange: null }); }
      }, 'query');
    }
  } catch (e) {}

  // (6) navigator.vendor
  def(navigator, 'vendor', () => '__HYDRA_VENDOR__');

  // (7) WebGL UNMASKED vendor/renderer spoof
  try {
    const patchGL = (proto) => {
      if (!proto || !proto.getParameter) return;
      const orig = proto.getParameter;
      proto.getParameter = _disguise(function (param) {
        if (param === 37445) { return '__HYDRA_WEBGL_VENDOR__'; }
        if (param === 37446) { return '__HYDRA_WEBGL_RENDERER__'; }
        return orig.call(this, param);
      }, 'getParameter');
    };
    if (typeof WebGLRenderingContext !== 'undefined') patchGL(WebGLRenderingContext.prototype);
    if (typeof WebGL2RenderingContext !== 'undefined') patchGL(WebGL2RenderingContext.prototype);
  } catch (e) {}

  // (8) navigator.hardwareConcurrency (>=4) + deviceMemory (>=8)
  def(navigator, 'hardwareConcurrency', () => __HYDRA_HW_CONCURRENCY__);
  def(navigator, 'deviceMemory', () => __HYDRA_DEVICE_MEMORY__);

  // (9) HTMLMediaElement.canPlayType for common codecs
  try {
    const proto = window.HTMLMediaElement && HTMLMediaElement.prototype;
    if (proto) {
      const orig = proto.canPlayType;
      proto.canPlayType = _disguise(function (type) {
        const t = String(type || '').toLowerCase();
        if (t.indexOf('audio/mpeg') !== -1 || t.indexOf('audio/mp4') !== -1 ||
            t.indexOf('audio/aac') !== -1 || t.indexOf('mp4a') !== -1) {
          return 'probably';
        }
        if (t.indexOf('video/mp4') !== -1 || t.indexOf('avc1') !== -1) {
          return 'probably';
        }
        if (t.indexOf('video/webm') !== -1 || t.indexOf('audio/webm') !== -1 ||
            t.indexOf('audio/ogg') !== -1 || t.indexOf('vp8') !== -1 || t.indexOf('vp9') !== -1) {
          return 'probably';
        }
        try { return orig ? orig.call(this, type) : ''; }
        catch (e) { return ''; }
      }, 'canPlayType');
    }
  } catch (e) {}

  // (10) iframe.contentWindow non-null shape
  try {
    const proto = window.HTMLIFrameElement && HTMLIFrameElement.prototype;
    const orig = proto && Object.getOwnPropertyDescriptor(proto, 'contentWindow');
    if (orig && orig.get) {
      Object.defineProperty(proto, 'contentWindow', {
        configurable: true,
        get() {
          const win = orig.get.call(this);
          if (win) return win;
          return new Proxy({}, {
            get(target, prop) {
              if (prop === 'self') return window;
              if (prop === 'frameElement') return null;
              if (prop === 'postMessage' || prop === 'close' || prop === 'focus' || prop === 'blur') {
                return function () {};
              }
              return undefined;
            },
            has() { return true; },
          });
        },
      });
    }
  } catch (e) {}

  // (11) strip 'HeadlessChrome' from the UA if present
  try {
    const ua = navigator.userAgent;
    if (ua && ua.indexOf('HeadlessChrome') !== -1) {
      const fixed = ua.replace('HeadlessChrome', 'Chrome');
      def(navigator, 'userAgent', () => fixed);
    }
  } catch (e) {}

  // ── Patches (12)-(15): automation-artifact & CDP-trace evasions adapted from
  //    OpenCLI src/browser/stealth.ts (Apache-2.0). These target the residue
  //    that CDP / Playwright / ChromeDriver leave behind, which fingerprinters
  //    scan for independently of the navigator spoofs above.

  // (12) remove automation-injected globals
  //      Playwright/Puppeteer set window.__playwright/__puppeteer; ChromeDriver
  //      injects cdc_-prefixed window props and $cdc_/$chrome_ document props
  //      (suffix varies by version, so scan rather than hardcode).
  try {
    try { delete window.__playwright; } catch (e) {}
    try { delete window.__puppeteer; } catch (e) {}
    for (const p of Object.getOwnPropertyNames(window)) {
      if (p.indexOf('cdc_') === 0 || p.indexOf('__cdc_') === 0) {
        try { delete window[p]; } catch (e) {}
      }
    }
    for (const p of Object.getOwnPropertyNames(document)) {
      if (p.indexOf('$cdc_') === 0 || p.indexOf('$chrome_') === 0) {
        try { delete document[p]; } catch (e) {}
      }
    }
  } catch (e) {}

  // (13) CDP stack-trace cleanup
  //      Runtime.evaluate injects scripts whose source URLs surface in
  //      new Error().stack (pptr:, debugger://, __playwright, ...). Sites read
  //      the stack to detect automation; filter those frames out.
  try {
    const d = Object.getOwnPropertyDescriptor(Error.prototype, 'stack');
    const pats = ['puppeteer_evaluation_script', 'pptr:', 'debugger://', '__playwright', '__puppeteer'];
    if (d && d.get) {
      Object.defineProperty(Error.prototype, 'stack', {
        configurable: true,
        get: function () {
          const raw = d.get.call(this);
          if (typeof raw !== 'string') return raw;
          return raw.split('\\n').filter((ln) => !pats.some((p) => ln.indexOf(p) !== -1)).join('\\n');
        },
      });
    }
  } catch (e) {}

  // (14) Performance API cleanup
  //      CDP injects timing entries with debugger/devtools URLs absent in
  //      normal browsing; filter them from the three getEntries* readers.
  try {
    const susp = ['debugger', 'devtools', '__puppeteer', '__playwright', 'pptr:'];
    const filt = (entries) => Array.isArray(entries)
      ? entries.filter((e) => !susp.some((p) => String(e && e.name || '').indexOf(p) !== -1))
      : entries;
    const P = window.Performance && Performance.prototype;
    if (P) {
      const g = P.getEntries, gt = P.getEntriesByType, gn = P.getEntriesByName;
      if (g) P.getEntries = function () { return filt(g.call(this)); };
      if (gt) P.getEntriesByType = function (t) { return filt(gt.call(this, t)); };
      if (gn) P.getEntriesByName = function (n, t) { return filt(gn.call(this, n, t)); };
    }
  } catch (e) {}

  // (15) window.outerWidth/outerHeight DevTools-docked defense
  //      A docked DevTools/CDP panel skews outer-vs-inner dimensions; sites
  //      compare them to detect it. If the delta looks suspicious, report a
  //      normal maximised-window relationship.
  try {
    const dw = window.outerWidth - window.innerWidth;
    const dh = window.outerHeight - window.innerHeight;
    if (dw > 100 || dh > 200) {
      def(window, 'outerWidth', () => window.innerWidth);
      const off = Math.max(40, Math.min(120, dh));
      def(window, 'outerHeight', () => window.innerHeight + off);
    }
  } catch (e) {}
})();
"""
        .replace("__HYDRA_LANGUAGES__", languages_json)
        .replace("__HYDRA_VENDOR__", STEALTH_VENDOR)
        .replace("__HYDRA_WEBGL_VENDOR__", STEALTH_WEBGL_VENDOR)
        .replace("__HYDRA_WEBGL_RENDERER__", STEALTH_WEBGL_RENDERER)
        .replace("__HYDRA_HW_CONCURRENCY__", str(STEALTH_HARDWARE_CONCURRENCY))
        .replace("__HYDRA_DEVICE_MEMORY__", str(STEALTH_DEVICE_MEMORY))
    )


#: The assembled evasion bundle, ready for ``page.add_init_script``.
STEALTH_EVASION_JS = _build_stealth_evasion_js()


def _stealth_mode_enabled(config: Any) -> bool:
    """Return whether the operator has opted into stealth evasions.

    Reads ``config.stealth_mode`` defensively: a missing attribute (older
    configs that predate the flag) reads as ``False`` so the evasions stay
    strictly opt-in and never engage without an explicit operator choice.
    """
    return bool(getattr(config, "stealth_mode", False))


#: mousedown->mouseup hold, in MILLISECONDS (Playwright's `delay` unit). Human press
#: durations cluster around 50-150ms; the ends are trimmed slightly so the range does
#: not itself look sampled from a textbook. Named rather than inlined because it is
#: the value under test in tests/test_click_has_human_hold_time.py.
_CLICK_HOLD_MS = (55.0, 145.0)


class _PerlinNoise2D:
    def __init__(self, seed: Optional[int] = None):
        if seed is not None:
            rng = random.Random(seed)
        else:
            rng = random.Random()
        self._perm = list(range(256))
        rng.shuffle(self._perm)
        self._perm = self._perm + self._perm
        self._gradients = [
            (1, 1), (-1, 1), (1, -1), (-1, -1),
            (1, 0), (-1, 0), (0, 1), (0, -1),
        ]

    @staticmethod
    def _fade(t: float) -> float:
        return t * t * t * (t * (t * 6 - 15) + 10)

    @staticmethod
    def _lerp(a: float, b: float, t: float) -> float:
        return a + t * (b - a)

    def _grad(self, hash_val: int, x: float, y: float) -> float:
        gx, gy = self._gradients[hash_val % 8]
        return gx * x + gy * y

    def noise(self, x: float, y: float) -> float:
        xi = int(math.floor(x)) & 255
        yi = int(math.floor(y)) & 255
        xf = x - math.floor(x)
        yf = y - math.floor(y)

        u = self._fade(xf)
        v = self._fade(yf)

        aa = self._perm[self._perm[xi] + yi]
        ab = self._perm[self._perm[xi] + yi + 1]
        ba = self._perm[self._perm[xi + 1] + yi]
        bb = self._perm[self._perm[xi + 1] + yi + 1]

        x1 = self._lerp(self._grad(aa, xf, yf), self._grad(ba, xf - 1, yf), u)
        x2 = self._lerp(self._grad(ab, xf, yf - 1), self._grad(bb, xf - 1, yf - 1), u)

        return self._lerp(x1, x2, v)


class BiometricCamouflage:
    def __init__(
        self,
        egress_policy: Optional[EgressPolicy] = None,
        config: Optional[Any] = None,
    ):
        self.wpm = 75
        self.typo_rate = 0.03
        self.current_mouse_pos = (100.0, 100.0)
        self._perlin = _PerlinNoise2D()
        self._egress_policy = egress_policy or EgressPolicy()
        self._guarded_pages: set[int] = set()
        self._response_tasks: Dict[int, set[asyncio.Task]] = {}
        self._response_denials: Dict[int, List[EgressDenied]] = {}
        #: How many responses could not report their connected peer. Counted so a
        #: downgrade is observable rather than merely logged -- if this climbs on
        #: ordinary sites, the peer check has stopped checking anything.
        self._unverified_peers: int = 0
        # Optional session config so the stealth-evasion gate can be read
        # from an already-threaded config (``config.stealth_mode``) without
        # every caller having to pass it explicitly on each call.
        self._config = config
        self._stealth_evasions_applied = False

    async def apply_stealth_evasions(self, page: Any, config: Any = None) -> bool:
        """Install the fingerprint-evasion bundle on *page* before navigation.

        The bundle (see :data:`STEALTH_EVASION_JS`) is added via
        ``page.add_init_script`` so it runs in every document -- including the
        first navigation -- before the target's own scripts. It is an
        OPERATOR OPT-IN: it engages only when ``config.stealth_mode`` (from the
        *config* argument, or the config threaded into the constructor) is
        truthy. When stealth mode is off this is a no-op and returns ``False``,
        leaving the browser's default fingerprint untouched.

        Args:
            page: The live Playwright page (or engine-equivalent) to protect.
                Must expose ``add_init_script``; a backend that does not is
                treated as "cannot apply" and returns ``False``.
            config: Optional per-call config override. When ``None`` the
                config supplied at construction time is used.

        Returns:
            ``True`` iff the evasion bundle was installed on *page*.
        """
        effective = config if config is not None else self._config
        if not _stealth_mode_enabled(effective):
            return False
        add_init = getattr(page, "add_init_script", None)
        if not callable(add_init):
            logger.debug("Head 5: page backend cannot add init scripts; evasions skipped.")
            return False
        await self._maybe_await(add_init(STEALTH_EVASION_JS))
        self._stealth_evasions_applied = True
        logger.info("Head 5: stealth fingerprint evasions installed (operator opt-in).")
        return True

    #: Above this length, non-secret text is filled in one shot (paste-like)
    #: instead of typed key-by-key. Char-by-char human typing of a long string
    #: (a wikitext edit, a comment, an essay) is both very slow (~0.3-0.5s/char,
    #: so a 60-char edit costs ~20s -- the C15/C17d heavy-page latency) AND unlike
    #: real users, who paste long content. Short fields (credentials, search
    #: terms, form inputs) stay human-paced, where per-keystroke timing is cheap
    #: and the more human signal. Secrets always stay key-by-key regardless of
    #: length (the H6 injection path is untouched).
    _FAST_FILL_THRESHOLD = 40

    async def human_type(self, element, text: str, is_secret: bool = False):
        """Types text into an element with human-like delays, speed variance, and corrections."""
        display_text = "***" if is_secret else text
        logger.info(f"Head 5: Typing '{display_text}' with human-like delays.")
        await element.focus()

        # Fast paste-like path for long, non-secret text (see _FAST_FILL_THRESHOLD).
        if not is_secret and len(text) > self._FAST_FILL_THRESHOLD:
            try:
                await element.fill(text)
                return
            except Exception as exc:  # noqa: BLE001 - fall back to keystrokes
                logger.debug("Head 5: fast fill failed (%s); typing key-by-key", exc)

        cps = (self.wpm * 5) / 60
        avg_delay = 1.0 / cps

        i = 0
        while i < len(text):
            char = text[i]

            if random.random() < self.typo_rate and len(text) > i + 1:
                typo_char = chr(ord(char) + random.choice([-1, 1]))
                await element.type(typo_char)
                await asyncio.sleep(avg_delay * random.uniform(0.5, 1.5))

                await asyncio.sleep(avg_delay * random.uniform(1.0, 2.0))
                await element.press("Backspace")
                await asyncio.sleep(avg_delay * random.uniform(0.5, 1.5))

            await element.type(char)
            await asyncio.sleep(avg_delay * random.uniform(0.5, 1.8))
            i += 1

    #: JS that writes a value through the element's NATIVE value setter and then
    #: announces it. Going through the prototype descriptor (rather than
    #: ``el.value = v``) is what makes a React/Vue controlled input notice: those
    #: frameworks shadow the instance property, so a plain assignment is
    #: swallowed and the component re-renders the old value. ``input`` then
    #: ``change``, both bubbling, is the exact pair a real user's interaction
    #: emits.
    _NATIVE_VALUE_SET_JS = """
    (el, v) => {
        const proto = (el instanceof HTMLTextAreaElement)
            ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const desc = Object.getOwnPropertyDescriptor(proto, 'value');
        if (desc && desc.set) { desc.set.call(el, v); } else { el.value = v; }
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        return el.value;
    }
    """

    @staticmethod
    def _native_value_agrees(requested: str, actual: str) -> bool:
        """Does the widget hold what we asked for?

        Agreement, not string identity: a colour input echoes ``#FF0000`` as
        ``#ff0000``, a number input may echo ``42`` as ``42.0``, and a time
        input with a seconds step echoes ``14:30`` as ``14:30:00``. Treating
        those as disagreement would turn working writes into false failures --
        the mirror-image error of the silent wrongness this check exists to
        stop.
        """
        want = str(requested).strip()
        got = str(actual).strip()
        if not got:
            return False
        if got == want or got.lower() == want.lower():
            return True
        try:
            return float(got) == float(want)
        except (TypeError, ValueError):
            pass
        # A widget may only ever WIDEN the value it was given (adding :00
        # seconds); it may never truncate or invent one.
        return got.lower().startswith(want.lower()) and len(want) >= 4

    async def human_set_native_value(self, element, value: str) -> bool:
        """Set a NATIVE VALUE WIDGET (date/time/month/week/datetime-local/
        number/range/colour) and report honestly whether it took.

        These controls have no character stream to type into (see
        :data:`NATIVE_VALUE_INPUT_TYPES` for the measured evidence). This is the
        H5-owned write for them: fill, and if the widget did not take it, fall
        back to the native value setter plus the ``input``/``change`` pair a
        controlled component listens for -- then READ THE WIDGET BACK.

        Returns ``True`` only when the widget itself agrees it holds *value*.
        Never raises: a write that could not be verified is a ``False``, which
        the executor turns into an error the agent loop can act on. Bounded: at
        most two write attempts and two read-backs, no waiting, no retry loop.
        """
        value = str(value)
        try:
            await self._maybe_await(element.focus())
        except Exception:  # noqa: BLE001 - focus is a nicety, not the write
            pass
        for attempt in ("fill", "native_setter"):
            try:
                if attempt == "fill":
                    await self._maybe_await(element.fill(value))
                else:
                    await self._maybe_await(
                        element.evaluate(self._NATIVE_VALUE_SET_JS, value)
                    )
            except Exception as exc:  # noqa: BLE001 - try the next strategy
                logger.debug("Head 5: native value %s failed (%s)", attempt, exc)
                continue
            try:
                actual = await self._maybe_await(element.input_value())
            except Exception:  # noqa: BLE001 - unreadable widget is unverifiable
                return False
            if self._native_value_agrees(value, actual):
                logger.info("Head 5: native value widget set to %r", value)
                return True
            logger.debug(
                "Head 5: native value %s left %r in the widget (wanted %r)",
                attempt, actual, value,
            )
        return False

    async def human_replace(self, element, text: str, is_secret: bool = False):
        """Replace a field value, then type through the normal H5 policy."""
        await element.focus()
        try:
            await element.fill("")
        except Exception:  # noqa: BLE001 - keyboard selection is the backend fallback
            await element.press("Control+A")
            await element.press("Backspace")
        await self.human_type(element, text, is_secret=is_secret)

    async def execute_injection(
        self,
        page,
        descriptor: "InjectionDescriptor",
        vault: "SecurityVault",
    ) -> None:
        """Resolve *descriptor* through *vault* and type the secret via ``human_type``.

        This is the Head-5-owned replacement for the optional-``camouflage``
        DOM-write path inside :meth:`SecurityVault.inject_secret`: the caller
        never hands this method (or anything it logs) a plaintext value --
        only an :class:`~hydra_aci.heads.head6_vault.InjectionDescriptor`
        (opaque ``handle_id`` + ``selector_hint`` + ``field_role``). The
        plaintext secret is resolved from *vault* **inside** this call via
        :meth:`SecurityVault.resolve_handle`, lives only as long as it takes
        to type it with ``human_type(..., is_secret=True)``, and is never
        assigned to a field on *descriptor*, logged, or returned.

        This collapses the sharp boundary violation in
        ``SecurityVault.inject_secret``'s fallback path (a raw
        ``element.evaluate`` DOM write of the plaintext secret when no
        ``camouflage`` is supplied) by making Head 5 -- not an *optional*
        parameter of Head 6 -- the sole owner of secret DOM injection.

        Args:
            page: Live Playwright page (or engine-equivalent) whose element
                (found via ``descriptor.selector_hint``) receives the typed
                value.
            descriptor: The opaque, non-secret
                :class:`~hydra_aci.heads.head6_vault.InjectionDescriptor`
                describing *where* to type and *which* handle to resolve --
                never a plaintext value.
            vault: The :class:`~hydra_aci.heads.head6_vault.SecurityVault`
                instance that minted the handle referenced by
                ``descriptor.handle_id``.

        Raises:
            Exception: If the element referenced by
                ``descriptor.selector_hint`` cannot be located on *page*.
            KeyError: Propagated from :meth:`SecurityVault.resolve_handle`
                if ``descriptor.handle_id`` is unknown to *vault*.
        """
        # Local import: head6_vault only imports this module under
        # TYPE_CHECKING, so importing SecretHandle at call time (rather than
        # at module scope) keeps H5 free of a runtime import edge onto H6.
        from .head6_vault import SecretHandle

        # Locate the element before resolving anything -- if the selector
        # can't be found there is no reason to have decrypted the secret.
        element = await page.wait_for_selector(descriptor.selector_hint, timeout=5000)
        if not element:
            raise Exception(f"Element {descriptor.selector_hint} not found")

        # Reconstruct a handle from the opaque handle_id alone. Any
        # domain/field_role claimed here is purely informational --
        # resolve_handle() enforces scope using the vault's own record
        # captured at secret_handle() mint time, so this cannot widen scope.
        handle = SecretHandle(handle_id=descriptor.handle_id)
        secret_value = vault.resolve_handle(handle)
        try:
            await self.human_type(element, secret_value, is_secret=True)
        finally:
            # The plaintext never outlives this call frame.
            del secret_value

    @staticmethod
    async def _evaluate_token_script(page, script: str, token: str) -> bool:
        backend = getattr(page, "_hydra_browser_backend", "")
        if backend == "patchright":
            return bool(
                await page.evaluate(
                    script,
                    token,
                    isolated_context=False,
                )
            )
        return bool(await page.evaluate(script, token))

    @staticmethod
    async def _inject_camoufox_token(page, challenge_type: str, token: str) -> bool:
        selectors = {
            "recaptcha": ("#g-recaptcha-response", '[name="g-recaptcha-response"]'),
            "hcaptcha": ('[name="h-captcha-response"]', '[name="g-recaptcha-response"]'),
            "turnstile": ('[name="cf-turnstile-response"]',),
        }.get(challenge_type, ())
        field_applied = False
        seen = set()
        for selector in selectors:
            try:
                handles = await page.query_selector_all(selector)
            except Exception:
                handles = []
            for handle in handles:
                identity = id(handle)
                if identity in seen:
                    continue
                seen.add(identity)
                try:
                    applied = await handle.evaluate(
                        """(element, value) => {
                            element.value = value;
                            element.innerHTML = value;
                            element.dispatchEvent(new Event('input', {bubbles: true}));
                            element.dispatchEvent(new Event('change', {bubbles: true}));
                            return element.value === value;
                        }""",
                        token,
                    )
                    field_applied = bool(applied) or field_applied
                except Exception:
                    continue

        callback_scripts = {
            "recaptcha": """(() => {
                const field = document.getElementById('g-recaptcha-response') ||
                    document.querySelector('[name="g-recaptcha-response"]');
                const token = field && field.value;
                if (!token) return false;
                let called = false;
                try {
                    const cfg = window['___grecaptcha_cfg'];
                    if (cfg && cfg.clients) {
                        Object.values(cfg.clients).forEach((client) => {
                            Object.values(client).forEach((obj) => {
                                if (!obj || typeof obj !== 'object') return;
                                ['callback','successCallback','verifyCallback'].forEach((key) => {
                                    if (typeof obj[key] === 'function') {
                                        obj[key](token); called = true;
                                    }
                                });
                            });
                        });
                    }
                } catch (_) {}
                return called;
            })()""",
            "hcaptcha": """(() => {
                const field = document.querySelector('[name="h-captcha-response"]') ||
                    document.querySelector('[name="g-recaptcha-response"]');
                const token = field && field.value;
                const widget = document.querySelector('.h-captcha,[data-hcaptcha-widget-id]');
                const name = widget && widget.getAttribute('data-callback');
                if (token && name && typeof window[name] === 'function') {
                    window[name](token); return true;
                }
                return false;
            })()""",
            "turnstile": """(() => {
                const field = document.querySelector('[name="cf-turnstile-response"]');
                const token = field && field.value;
                const widget = document.querySelector('.cf-turnstile,[data-cf-turnstile]');
                const name = widget &&
                    (widget.getAttribute('data-callback') || widget.getAttribute('data-cf-callback'));
                if (token && name && typeof window[name] === 'function') {
                    window[name](token); return true;
                }
                return false;
            })()""",
        }
        callback_applied = False
        script = callback_scripts.get(challenge_type)
        if script:
            try:
                callback_applied = bool(await page.evaluate(f"mw:{script}"))
            except Exception:
                callback_applied = False
        return field_applied or callback_applied

    async def inject_captcha_token(self, page, challenge_type: str, token: str) -> bool:
        """Write a solver-returned captcha token into the page DOM (Head-5-owned effect).

        This is the H5 write seam for Head 7's :meth:`HitlRouter._inject_solution`.
        H7 owns the *intent* (which challenge, which solved token) but performs
        no DOM write itself; the three ``page.evaluate`` mutation payloads
        (reCAPTCHA / hCaptcha / Turnstile), the try/except resilience, and the
        success log all live here so the H6/H7 "never write to the page"
        invariant holds.

        The *token* is passed as a Playwright positional argument (second arg to
        ``page.evaluate``) so it never touches the JS source string and cannot
        break out of the intended expression regardless of its content -- the
        anti-injection invariant preserved verbatim from the relocated H7 body.

        Design notes per challenge type:
        - reCAPTCHA v2: sets value+innerHTML on the hidden textarea, dispatches
          input+change events, then iterates ALL clients in ___grecaptcha_cfg.clients
          (not a hardcoded [0]) and calls any function-valued callback found in each
          client's nested properties. Everything is guarded with try/catch.
        - hCaptcha: sets both h-captcha-response and g-recaptcha-response textarea
          fields; only calls hcaptcha.execute() if it exists and is a function (some
          embeds do not expose the global). Dispatches change events for SPA listeners.
        - Turnstile: 'turnstile.getTokenCallback' does NOT exist in the CF API -- it is
          removed. Sets the cf-turnstile-response input value and dispatches change;
          if a data-callback attribute names a global function, calls it with the token.
        """
        try:
            if getattr(page, "_hydra_browser_backend", "") == "camoufox":
                applied = await self._inject_camoufox_token(page, challenge_type, token)
                if applied:
                    logger.info(f"Head 5: Injected {challenge_type} solution token into page.")
                return applied

            if challenge_type == "recaptcha":
                applied = await self._evaluate_token_script(
                    page,
                    """(t) => {
                        var applied = false;
                        try {
                            var ta = document.getElementById('g-recaptcha-response');
                            if (ta) {
                                ta.value = t;
                                ta.innerHTML = t;
                                ta.dispatchEvent(new Event('input', {bubbles:true}));
                                ta.dispatchEvent(new Event('change', {bubbles:true}));
                                applied = true;
                            }
                        } catch(e) {}
                        try {
                            var cfg = window['___grecaptcha_cfg'];
                            if (cfg && cfg.clients) {
                                Object.values(cfg.clients).forEach(function(client) {
                                    try {
                                        Object.values(client).forEach(function(obj) {
                                            try {
                                                if (obj && typeof obj === 'object') {
                                                    ['callback','successCallback','verifyCallback'].forEach(function(k) {
                                                        try {
                                                            if (typeof obj[k] === 'function') {
                                                                obj[k](t);
                                                                applied = true;
                                                            }
                                                        } catch(e) {}
                                                    });
                                                }
                                            } catch(e) {}
                                        });
                                    } catch(e) {}
                                });
                            }
                        } catch(e) {}
                        return applied;
                    }""",
                    token,
                )
            elif challenge_type == "hcaptcha":
                applied = await self._evaluate_token_script(
                    page,
                    """(t) => {
                        var applied = false;
                        try {
                            var hta = document.querySelector('[name="h-captcha-response"]');
                            if (hta) {
                                hta.value = t;
                                hta.innerHTML = t;
                                hta.dispatchEvent(new Event('change', {bubbles:true}));
                                applied = true;
                            }
                        } catch(e) {}
                        try {
                            var gta = document.querySelector('[name="g-recaptcha-response"]');
                            if (gta) {
                                gta.value = t;
                                gta.innerHTML = t;
                                gta.dispatchEvent(new Event('change', {bubbles:true}));
                                applied = true;
                            }
                        } catch(e) {}
                        try {
                            var widget = document.querySelector('.h-captcha,[data-hcaptcha-widget-id]');
                            var cbName = widget && widget.getAttribute('data-callback');
                            if (cbName && typeof window[cbName] === 'function') {
                                window[cbName](t);
                                applied = true;
                            }
                        } catch(e) {}
                        return applied;
                    }""",
                    token,
                )
            elif challenge_type == "turnstile":
                applied = await self._evaluate_token_script(
                    page,
                    """(t) => {
                        var applied = false;
                        try {
                            var inp = document.querySelector('[name="cf-turnstile-response"]');
                            if (inp) {
                                inp.value = t;
                                inp.dispatchEvent(new Event('change', {bubbles:true}));
                                applied = true;
                            }
                        } catch(e) {}
                        try {
                            var widget = document.querySelector('.cf-turnstile,[data-cf-turnstile]');
                            var cbName = widget && (widget.getAttribute('data-callback') || widget.getAttribute('data-cf-callback'));
                            if (cbName && typeof window[cbName] === 'function') {
                                window[cbName](t);
                                applied = true;
                            }
                        } catch(e) {}
                        return applied;
                    }""",
                    token,
                )
            else:
                # Unknown challenge type: do not call evaluate at all.
                logger.debug(f"Head 5: No injection logic for unknown challenge type '{challenge_type}'.")
                return False
            if applied:
                logger.info(f"Head 5: Injected {challenge_type} solution token into page.")
            return applied
        except Exception as e:
            logger.warning(f"Head 5: Could not auto-inject solution token: {e}. Token may need manual insertion.")
            return False

    async def apply_challenge_solution(self, page, descriptor, material) -> bool:
        """Apply one private solver result through the Head-5 mutation seam.

        The method accepts the one-shot material produced by Head 7, performs
        no serialization, and never logs solution values. Token widgets,
        multi-field GeeTest/Arkose responses, session cookies, and image-text
        answers share this single browser-effect boundary.
        """
        from ..challenges.models import ChallengeKind

        values = dict(material.values)
        kind = descriptor.kind
        token = values.get("token")
        if kind in {
            ChallengeKind.RECAPTCHA_V2,
            ChallengeKind.RECAPTCHA_V3,
            ChallengeKind.RECAPTCHA_ENTERPRISE_V2,
            ChallengeKind.RECAPTCHA_ENTERPRISE_V3,
        }:
            return isinstance(token, str) and bool(token) and await self.inject_captcha_token(page, "recaptcha", token)
        if kind is ChallengeKind.HCAPTCHA:
            return isinstance(token, str) and bool(token) and await self.inject_captcha_token(page, "hcaptcha", token)
        if kind is ChallengeKind.TURNSTILE:
            return isinstance(token, str) and bool(token) and await self.inject_captcha_token(page, "turnstile", token)

        if kind in {ChallengeKind.ARKOSE, ChallengeKind.GEETEST_V3, ChallengeKind.GEETEST_V4}:
            if not values:
                return False
            applied = bool(await page.evaluate(
                """(solution) => {
                    let applied = false;
                    const setValue = (name, value) => {
                        if (!value) return false;
                        const input = Array.from(document.querySelectorAll('[name]'))
                            .find((candidate) => candidate.getAttribute('name') === String(name));
                        if (!input) return false;
                        input.value = value;
                        input.dispatchEvent(new Event('input', {bubbles: true}));
                        input.dispatchEvent(new Event('change', {bubbles: true}));
                        return true;
                    };
                    if (solution.token) {
                        applied = setValue('fc-token', solution.token) || applied;
                        try {
                            if (typeof window.funcaptchaCallback === 'function') {
                                window.funcaptchaCallback(solution.token);
                                applied = true;
                            }
                        } catch (_) {}
                    }
                    Object.entries(solution).forEach(([name, value]) => {
                        applied = setValue(name, value) || applied;
                    });
                    return applied;
                }""",
                values,
            ))
            return applied

        if kind in {ChallengeKind.AWS_WAF, ChallengeKind.DATADOME, ChallengeKind.CLOUDFLARE_MANAGED}:
            raw_cookie = values.get("cookie")
            if not raw_cookie and values.get("aws_waf_token"):
                raw_cookie = f"aws-waf-token={values['aws_waf_token']}"
            cookies = [
                {"name": key.split(":", 1)[1], "value": value}
                for key, value in values.items()
                if key.startswith("cookie:") and key.split(":", 1)[1] and value
            ]
            if raw_cookie:
                first_cookie = str(raw_cookie).split(";", 1)[0]
                if "=" in first_cookie:
                    name, value = first_cookie.split("=", 1)
                    if name.strip():
                        cookies.append({"name": name.strip(), "value": value})
            if not cookies:
                return False
            host = urlsplit(descriptor.page_url).hostname or ""
            context = getattr(page, "context", None)
            if callable(context):
                context = context()
            add_cookies = getattr(context, "add_cookies", None)
            if not host or not callable(add_cookies):
                return False
            await add_cookies(
                [
                    {**cookie, "domain": host, "path": "/"}
                    for cookie in cookies
                ]
            )
            if material.user_agent:
                set_headers = getattr(page, "set_extra_http_headers", None)
                if callable(set_headers):
                    await set_headers({"User-Agent": material.user_agent})
            return True

        if kind is ChallengeKind.IMAGE_TO_TEXT:
            answer = values.get("text") or token
            if not answer:
                return False
            selectors = (
                "input[name*='captcha']",
                "input[id*='captcha']",
                "input[autocomplete='off']",
            )
            for selector in selectors:
                element = await page.query_selector(selector)
                if element is not None:
                    await self.human_type(element, answer, is_secret=True)
                    return True
            return False
        return False

    async def adaptive_locate(self, page, target_name: str, target_role: str = ""):
        """
        Inspired by Scrapling's adaptive element tracking.
        Uses JS-based similarity algorithms to locate elements if strict selectors fail or are brittle.

        MAIN DOCUMENT FIRST, CHILD FRAMES ONLY ON A MISS. The scoring JS runs
        ``document.querySelectorAll``, which cannot see across a document
        boundary, so a form whose fields live in an ``<iframe>`` (a consent
        wall, an embedded checkout, a comment widget, a docs sandbox) was
        unreachable by construction -- ``_resolve_form_input`` returned ``None``
        live and the executor shipped the consequence as advice ("may be ...
        inside an iframe -- try a different field/selector"), which is an error
        message standing in for a capability. Searching frames only after the
        main document has missed means no page that resolves today can change
        behaviour, and an advertising iframe can never hijack a field the real
        page already offered. Bounded by :data:`MAX_FRAMES_SEARCHED`; a frame
        that detaches mid-sweep is skipped, never fatal.

        The sweep is only as honest as the scorer it runs: see the NAME-BLIND
        GUARD in :meth:`_adaptive_locate_in_document`. Without it a frame's
        first same-role control answered a request for a field that exists in no
        document at all, which is worse than the wall the sweep removed.
        """
        logger.info(f"Head 5: Adaptively locating '{target_name}' (role: {target_role})")
        element = await self._adaptive_locate_in_document(page, target_name, target_role)
        if element is not None:
            return element
        for frame in self._searchable_child_frames(page):
            try:
                element = await self._adaptive_locate_in_document(
                    frame, target_name, target_role
                )
            except Exception as exc:  # noqa: BLE001 - a detached frame is not fatal
                logger.debug("Head 5: frame search skipped (%s)", exc)
                continue
            if element is not None:
                logger.info(
                    "Head 5: '%s' resolved inside a child frame (main document missed)",
                    target_name,
                )
                return element
        return None

    @staticmethod
    def _searchable_child_frames(page) -> List[Any]:
        """The page's child frames, main frame excluded, capped at
        :data:`MAX_FRAMES_SEARCHED`. A backend exposing no ``frames`` yields
        nothing, so it behaves exactly as it did before."""
        frames = getattr(page, "frames", None)
        if not isinstance(frames, (list, tuple)):
            return []
        main = getattr(page, "main_frame", None)
        children = [f for f in frames if f is not main and f is not page]
        return children[:MAX_FRAMES_SEARCHED]

    async def _adaptive_locate_in_document(
        self, document, target_name: str, target_role: str = ""
    ):
        """Run the similarity scorer inside ONE document (a page or a frame)."""

        js_code = """
        ([targetName, targetRole]) => {
            const elements = Array.from(document.querySelectorAll('button, input, a, select, textarea, [role="button"], [role="link"], [role="menuitem"], [role="tab"], [role="switch"], [tabindex]'));

            let bestMatch = null;
            let highestScore = 0;

            const normalize = (text) => (text || '').toLowerCase().replace(/\\s+/g, ' ').trim();
            const target = normalize(targetName);

            // AN EMPTY TARGET NAMES NOTHING, so it can match nothing. Every
            // string `includes('')`, so an empty target used to score +50 on
            // the FIRST scored element and hand back a control the caller never
            // asked for (measured: a hidden input#code). A caller with no name
            // must get an honest miss.
            if (!target) return null;

            const labelText = (el) => {
                // Fold the element's associated visible label into its
                // scorable text: an explicit <label for="id"> and/or a
                // wrapping <label>. Guarded so a malformed id/DOM never throws.
                let out = '';
                try {
                    if (el.id && window.CSS && CSS.escape) {
                        const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                        if (lbl) out += ' ' + (lbl.innerText || '');
                    }
                    const wrap = el.closest ? el.closest('label') : null;
                    if (wrap) out += ' ' + (wrap.innerText || '');
                } catch (e) { /* best-effort */ }
                return out;
            };

            for (let el of elements) {
                const tag = el.tagName.toLowerCase();
                // A form field's IDENTITY is its accessible name (aria-label /
                // placeholder / name / id / associated <label>), NOT its value:
                // a textarea/input that already holds content (e.g. Wikipedia's
                // pre-filled #wpTextbox1 sandbox text, aria-label "Wikitext
                // source editor") must still be locatable by its name. The old
                // `innerText || value || ...` chain took the value first, so a
                // filled field scored against its CONTENT and never matched.
                const idText = normalize([
                    el.getAttribute('aria-label'),
                    el.getAttribute('placeholder'),
                    el.getAttribute('title'),
                    el.name,
                    el.id,
                ].filter(Boolean).join(' ') + ' ' + labelText(el));
                const content = normalize(el.innerText || el.value || '');
                const isField = (tag === 'input' || tag === 'textarea' || tag === 'select');
                // Fields: identity first, content only as a fallback. Buttons/
                // links: their visible text is the identity, then any aria-label.
                const text = isField ? (idText || content) : (content || idText);
                if (!text) continue;
                // Skip LANDMARK/CONTAINER elements (e.g. <main tabindex="-1">, a
                // skip-link target; nav/section/form/div wrappers). Their
                // innerText is the whole page subtree, so they trivially
                // "contain" any target and hijack the match away from the real
                // control (the KFF <main id=main> was winning "1. Select a
                // State" over the actual <select>). A genuine control's label is
                // short; a container with huge text is never the intended target.
                const CONTAINER_TAGS = {main:1, nav:1, section:1, article:1, header:1,
                                        footer:1, aside:1, body:1, form:1, ul:1, ol:1,
                                        table:1, tbody:1, div:1, span:1};
                if (CONTAINER_TAGS[tag] && !isField) continue;
                if (text.length > 120) continue;

                // THE NAME DECIDES. Everything below scores how well this
                // element's accessible name answers the name the caller asked
                // for; the role is only ever a tie-break ON TOP of that.
                let nameScore = 0;

                if (text === target) nameScore = 100;
                else if (text.includes(target) || target.includes(text)) nameScore = 50;
                else {
                    const targetWords = target.split(' ');
                    const textWords = text.split(' ');
                    let overlap = 0;
                    for (let w of targetWords) {
                        if (w.length > 2 && textWords.includes(w)) overlap++;
                    }
                    if (overlap > 0) {
                        nameScore = (overlap / Math.max(targetWords.length, textWords.length)) * 40;
                    }
                }

                // NAME-BLIND GUARD. An element whose name has NOTHING to do with
                // the request is not a candidate, however well its role fits.
                // The role bonus used to be additive over a zero name score, so
                // `role or "input"` (what the executor's form path passes) made
                // EVERY <input> score 20 for EVERY target and the first in
                // document order won -- live, a hidden input#code was handed
                // back for 'zzz-no-such-field-anywhere'. The frame sweep
                // inherited it: a child frame's first field answered a question
                // about a field that exists nowhere. A miss must stay a miss.
                if (nameScore <= 0) continue;

                let score = nameScore;

                const elRole = (el.tagName.toLowerCase() === 'a') ? 'link' :
                               (el.tagName.toLowerCase() === 'input') ? 'input' :
                               (el.tagName.toLowerCase() === 'button') ? 'button' :
                               el.getAttribute('role') || '';

                if (targetRole && elRole.includes(targetRole)) {
                    score += 20;
                }

                if (score > highestScore) {
                    highestScore = score;
                    bestMatch = el;
                }
            }
            return bestMatch;
        }
        """
        handle = await document.evaluate_handle(js_code, [target_name, target_role])

        is_element = await document.evaluate(
            "(handle) => handle instanceof Element", handle
        )
        if not is_element:
            logger.debug(
                "Head 5: adaptive locate found no element for '%s' in this document",
                target_name,
            )
            return None

        return handle.as_element()

    async def human_move_and_click(self, page, target_name: str = "", role: str = "", element=None, fallback_selector: str = ""):
        """Calculates Bezier curve path and moves mouse organically before clicking."""
        logger.info(f"Head 5: Moving mouse to click target: {target_name or fallback_selector}")

        if element is None:
            if fallback_selector:
                try:
                    element = await page.wait_for_selector(fallback_selector, timeout=2000)
                except Exception:
                    logger.warning(f"Head 5: Strict selector '{fallback_selector}' failed. Triggering Scrapling-style adaptive locator...")
                    element = await self.adaptive_locate(page, target_name, role)
            else:
                element = await self.adaptive_locate(page, target_name, role)

        if not element:
            raise Exception(f"Failed to locate target element '{target_name}' for clicking.")

        # ``bounding_box()`` may return valid page coordinates for an element far
        # below the viewport. Sending a raw mouse click to those coordinates is a
        # silent no-op, yet the browser backend reports no error. Bring the exact
        # resolved control into view before calculating the biometric pointer path.
        scroll_into_view = getattr(element, "scroll_into_view_if_needed", None)
        if callable(scroll_into_view):
            try:
                await self._maybe_await(scroll_into_view(timeout=5000))
            except TypeError:
                await self._maybe_await(scroll_into_view())
            except Exception as exc:  # noqa: BLE001 - bounded click fallbacks remain
                logger.debug(
                    "Head 5: could not scroll click target into view (%s); "
                    "continuing with bounded actionability fallbacks",
                    exc,
                )

        async def bounded_element_click() -> None:
            try:
                await element.click(timeout=8000)
            except Exception:
                try:
                    await element.click(timeout=3000, force=True)
                except Exception:
                    try:
                        await element.evaluate("el => el.click && el.click()")
                    except Exception:
                        raise

        box = await element.bounding_box()
        if not box:
            # No layout box: the element is off-screen or covered (e.g. behind a
            # cookie-consent overlay). A bare element.click() would block on
            # Playwright's 30s actionability wait -- one such stuck click burns
            # the whole run budget (observed on Guardian's consent wall / the
            # Wikipedia edit notice). Bound it, then fall back to a force click
            # and finally a direct DOM dispatch so the run fails FAST and can
            # move on instead of hanging.
            await bounded_element_click()
            return

        # A visible box can still sit beneath a cookie/consent/dialog layer.
        # Raw mouse input would hit that covering element and report no error.
        # The read-only hit test lets the H5-owned actionability fallback handle
        # the overlay instead of recording a click that never reached its target.
        evaluate = getattr(element, "evaluate", None)
        if callable(evaluate):
            try:
                receives_pointer = await self._maybe_await(evaluate("""
                    el => {
                      const r = el.getBoundingClientRect();
                      const hit = document.elementFromPoint(
                        r.left + r.width / 2, r.top + r.height / 2);
                      return Boolean(hit && (hit === el || el.contains(hit)));
                    }
                """))
            except Exception:  # noqa: BLE001 - unknown means retain biometric path
                receives_pointer = None
            if receives_pointer is False:
                await bounded_element_click()
                return

        target_x = box["x"] + box["width"] / 2 + random.uniform(-5, 5)
        target_y = box["y"] + box["height"] / 2 + random.uniform(-5, 5)

        await self.human_mouse_click_at(page, target_x, target_y)

    @staticmethod
    def _resolve_locator_scope(scope: Any, selector: Optional[str]) -> Any:
        if selector is None:
            return scope
        locate = getattr(scope, "locator", None)
        if not callable(locate):
            raise TypeError("frame/locator scope does not expose locator()")
        return locate(selector)

    async def human_click_locator(
        self,
        page: Any,
        scope: Any,
        *,
        selector: Optional[str] = None,
        target_name: str = "",
    ) -> None:
        """Click a locator, including one nested beneath a FrameLocator."""
        locator = self._resolve_locator_scope(scope, selector)
        await self.human_move_and_click(
            page,
            target_name=target_name,
            element=locator,
        )

    async def human_fill_locator(
        self,
        scope: Any,
        text: str,
        *,
        selector: Optional[str] = None,
        is_secret: bool = False,
    ) -> None:
        """Fill a locator or frame-nested locator through H5 typing policy."""
        locator = self._resolve_locator_scope(scope, selector)
        await self.human_type(locator, text, is_secret=is_secret)

    async def human_press_locator(
        self,
        scope: Any,
        key: str,
        *,
        selector: Optional[str] = None,
    ) -> None:
        """Press a key on a locator without leaking the mutation outside H5."""
        locator = self._resolve_locator_scope(scope, selector)
        await asyncio.sleep(random.uniform(0.03, 0.12))
        await self._maybe_await(locator.press(key))
        await asyncio.sleep(random.uniform(0.02, 0.08))

    async def human_set_input_files_locator(
        self,
        scope: Any,
        paths: Any,
        *,
        selector: Optional[str] = None,
    ) -> None:
        """Attach caller-authorized files without exposing a raw browser mutator."""
        locator = self._resolve_locator_scope(scope, selector)
        await asyncio.sleep(random.uniform(0.03, 0.10))
        await self._maybe_await(locator.set_input_files(paths))
        await asyncio.sleep(random.uniform(0.02, 0.08))

    async def human_select_locator(
        self,
        scope: Any,
        value: Any = None,
        *,
        selector: Optional[str] = None,
        **kwargs: Any,
    ) -> Any:
        """Select an option on a locator or frame-nested locator through H5."""
        locator = self._resolve_locator_scope(scope, selector)
        await asyncio.sleep(random.uniform(0.05, 0.18))
        if value is not None:
            result = await self._maybe_await(locator.select_option(value, **kwargs))
        else:
            result = await self._maybe_await(locator.select_option(**kwargs))
        await asyncio.sleep(random.uniform(0.03, 0.10))
        return result

    async def human_move_pointer(self, page: Any, x: float, y: float) -> None:
        """Move the pointer through H5 without clicking."""
        await self._move_mouse_to(page, float(x), float(y))

    def govern_page_actions(self, page: Any) -> Any:
        """Return a read-through page view that keeps mutations inside H5."""
        if isinstance(page, _H5PageView):
            return page
        return _H5PageView(self, page)

    @staticmethod
    def _preview_number(
        event: Mapping[str, Any],
        key: str,
        *,
        minimum: float,
        maximum: float,
        integer: bool = False,
    ) -> float | int:
        value = event.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"preview input {key!r} must be numeric")
        number = float(value)
        if not math.isfinite(number) or not minimum <= number <= maximum:
            raise ValueError(f"preview input {key!r} is outside the allowed range")
        if integer:
            if not number.is_integer():
                raise ValueError(f"preview input {key!r} must be an integer")
            return int(number)
        return number

    async def apply_preview_input(
        self, page: Any, event: Mapping[str, Any]
    ) -> None:
        """Apply one validated human-preview event through Head 5.

        Supported event shapes::

            {"type": "pointer", "action": "move|click|down|up", "x": 1, "y": 2}
            {"type": "keyboard", "action": "press|down|up", "key": "Enter"}
            {"type": "keyboard", "action": "text", "text": "operator input"}
            {"type": "scroll", "delta_x": 0, "delta_y": 250}
            {"type": "resize", "width": 1280, "height": 720}

        Text is deliberately never logged. Invalid and unsupported events fail
        closed before invoking a browser actuator.
        """
        if not isinstance(event, Mapping):
            raise ValueError("preview input event must be a mapping")
        event_type = event.get("type")
        if not isinstance(event_type, str) or not event_type:
            raise ValueError("preview input event requires a type")

        if event_type == "pointer":
            action = event.get("action")
            if action not in {"move", "click", "down", "up"}:
                raise ValueError("unsupported preview pointer action")
            x = self._preview_number(
                event, "x", minimum=0, maximum=100_000
            )
            y = self._preview_number(
                event, "y", minimum=0, maximum=100_000
            )
            button = event.get("button", "left")
            if button not in {"left", "middle", "right"}:
                raise ValueError("unsupported preview pointer button")
            mouse = getattr(page, "mouse", None)
            pointer_action = getattr(mouse, action, None)
            if not callable(pointer_action):
                raise ValueError(f"browser cannot apply pointer {action}")
            if action != "move" and not callable(getattr(mouse, "move", None)):
                raise ValueError("browser cannot apply pointer move")
            if action == "move":
                await self.human_move_pointer(page, x, y)
                return
            if action == "click":
                click_count = (
                    int(
                        self._preview_number(
                            event,
                            "click_count",
                            minimum=1,
                            maximum=3,
                            integer=True,
                        )
                    )
                    if "click_count" in event
                    else 1
                )
                await self.human_mouse_click_at(
                    page,
                    x,
                    y,
                    button=button,
                    click_count=click_count,
                )
                return
            await self.human_move_pointer(page, x, y)
            await self._maybe_await(pointer_action(button=button))
            return

        if event_type == "keyboard":
            action = event.get("action")
            if action not in {"press", "down", "up", "text"}:
                raise ValueError("unsupported preview keyboard action")
            if action == "text":
                text = event.get("text")
                if not isinstance(text, str) or len(text) > 100_000:
                    raise ValueError("preview text must be a bounded string")
                insert_text = getattr(page.keyboard, "insert_text", None)
                if not callable(insert_text):
                    raise ValueError("browser cannot apply preview text")
                await self._maybe_await(insert_text(text))
                return
            key = event.get("key")
            if not isinstance(key, str) or not key or len(key) > 128:
                raise ValueError("preview keyboard input requires a bounded key")
            if action == "press":
                await self.human_press_key(page, key)
                return
            key_action = getattr(page.keyboard, action, None)
            if not callable(key_action):
                raise ValueError(f"browser cannot apply keyboard {action}")
            await self._maybe_await(key_action(key))
            return

        if event_type == "scroll":
            delta_x = self._preview_number(
                event, "delta_x", minimum=-100_000, maximum=100_000
            )
            delta_y = self._preview_number(
                event, "delta_y", minimum=-100_000, maximum=100_000
            )
            await self.human_scroll(page, int(delta_x), int(delta_y))
            return

        if event_type == "resize":
            width = self._preview_number(
                event, "width", minimum=1, maximum=16_384, integer=True
            )
            height = self._preview_number(
                event, "height", minimum=1, maximum=16_384, integer=True
            )
            resize = getattr(page, "set_viewport_size", None)
            if not callable(resize):
                raise ValueError("browser cannot resize the preview viewport")
            await self._maybe_await(
                resize({"width": width, "height": height})
            )
            return

        raise ValueError(f"unsupported preview input type: {event_type}")

    async def _maybe_await(self, value):
        if inspect.isawaitable(value):
            return await value
        return value

    async def _move_mouse_to(self, page, target_x: float, target_y: float):
        start_x, start_y = self.current_mouse_pos

        steps = self._generate_bezier_path((start_x, start_y), (target_x, target_y))

        for x, y in steps:
            await self._maybe_await(page.mouse.move(x, y))
            self.current_mouse_pos = (x, y)
            await asyncio.sleep(random.uniform(0.005, 0.015))

    async def human_mouse_click_at(
        self,
        page: Any,
        x: float,
        y: float,
        *,
        button: str = "left",
        click_count: int = 1,
    ) -> None:
        """Move organically to screen coordinates and click there."""
        target_x = float(x)
        target_y = float(y)
        logger.info(f"Head 5: Moving mouse to click coordinates ({target_x:.1f}, {target_y:.1f})")
        await self._move_mouse_to(page, target_x, target_y)
        # `delay` is the mousedown->mouseup hold, in ms. Without it Playwright
        # defaults to 0: both events land in the SAME event-loop tick, giving a ~0ms
        # press that page JS can measure directly off the timestamp delta. That undid
        # the Bezier+Perlin approach immediately above -- an organic path ending in an
        # instantaneous press is a WORSE signal than a straight line would be, because
        # the two disagree. Randomised per click, since a fixed hold is its own
        # fingerprint.
        await self._maybe_await(
            page.mouse.click(
                target_x,
                target_y,
                button=button,
                click_count=click_count,
                delay=random.uniform(*_CLICK_HOLD_MS),
            )
        )

    #: Intermediate mouse positions between grab and release. A press-then-jump
    #: with no motion in between is not a drag to a page: jQuery UI's
    #: draggable/slider, HTML5 dragover, and every custom price filter listen for
    #: mousemove/pointermove and will not update without them. Named so the
    #: motion budget of an unattended drag is observable rather than implicit.
    _DRAG_MOVE_STEPS = 12
    #: Hard ceiling on one drag's mouse work. Twelve steps of human pacing is
    #: well under this; the bound exists so a pathological page cannot make an
    #: unattended drag run forever.
    DRAG_TIMEOUT_SECONDS = 20.0

    async def human_drag(
        self,
        page: Any,
        source: Any,
        target: Any = None,
        *,
        dx: float = 0.0,
        dy: float = 0.0,
    ) -> Dict[str, Any]:
        """Press on *source*, move, and release -- on *target* if given, else at
        an offset of (*dx*, *dy*) from the source's centre.

        This is the H5-owned drag: the pointer travels the same Bezier/Perlin
        path every other H5 pointer action uses, the button is held across
        several intermediate moves (a jump from grab to release is not a drag to
        any real widget), and the release is a separate event. Custom sliders,
        jQuery UI draggables and HTML5 drop zones all need exactly this.

        Returns the geometry it actually executed so the caller can report what
        happened rather than assert it. Raises only if the source cannot be
        located on screen -- a drag whose grab point does not exist is a failure
        the agent loop must see, not something to approximate.
        """
        src_box = await self._maybe_await(source.bounding_box())
        if not src_box:
            raise ValueError("drag source is not visible on the page (no bounding box)")
        sx = float(src_box["x"]) + float(src_box["width"]) / 2.0
        sy = float(src_box["y"]) + float(src_box["height"]) / 2.0
        if target is not None:
            dst_box = await self._maybe_await(target.bounding_box())
            if not dst_box:
                raise ValueError("drag target is not visible on the page (no bounding box)")
            tx = float(dst_box["x"]) + float(dst_box["width"]) / 2.0
            ty = float(dst_box["y"]) + float(dst_box["height"]) / 2.0
        else:
            tx, ty = sx + float(dx), sy + float(dy)

        logger.info(
            "Head 5: dragging (%.1f, %.1f) -> (%.1f, %.1f)", sx, sy, tx, ty
        )
        mouse = page.mouse
        await self._move_mouse_to(page, sx, sy)
        await self._maybe_await(mouse.down())
        await asyncio.sleep(random.uniform(0.05, 0.15))
        for step in range(1, self._DRAG_MOVE_STEPS + 1):
            ratio = step / self._DRAG_MOVE_STEPS
            # Ease-in-out plus a little lateral jitter: a perfectly straight
            # constant-velocity path is itself a bot signal, and some widgets
            # only commit on a move that actually crosses their threshold.
            eased = ratio * ratio * (3.0 - 2.0 * ratio)
            jitter = 0.0 if step == self._DRAG_MOVE_STEPS else random.uniform(-1.5, 1.5)
            await self._maybe_await(
                mouse.move(sx + (tx - sx) * eased + jitter, sy + (ty - sy) * eased + jitter)
            )
            await asyncio.sleep(random.uniform(0.012, 0.035))
        await self._maybe_await(mouse.move(tx, ty))
        await asyncio.sleep(random.uniform(0.05, 0.15))
        await self._maybe_await(mouse.up())
        self.current_mouse_pos = (tx, ty)
        return {"from": [sx, sy], "to": [tx, ty], "steps": self._DRAG_MOVE_STEPS}

    async def human_press_key(self, page, key: str):
        """Press a key through Head 5 so keyboard actions share timing governance."""
        logger.info("Head 5: Pressing key with human-like pacing.")
        await asyncio.sleep(random.uniform(0.03, 0.12))
        await self._maybe_await(page.keyboard.press(key))
        await asyncio.sleep(random.uniform(0.02, 0.08))

    async def human_select_option(self, page, selector: str, value: str):
        """Select an option through Head 5 with a small interaction delay."""
        logger.info(f"Head 5: Selecting option in {selector!r}.")
        await asyncio.sleep(random.uniform(0.05, 0.18))
        last_error: Optional[Exception] = None
        for kwargs in ({"label": value}, {"value": value}):
            try:
                result = await self._maybe_await(page.select_option(selector, **kwargs))
                if result:
                    await asyncio.sleep(random.uniform(0.03, 0.10))
                    return result
            except Exception as exc:  # noqa: BLE001 - try the other stable identity
                last_error = exc
        if last_error is not None:
            raise last_error
        raise ValueError(f"No option matched in {selector!r}")

    async def human_set_input_files(self, page, selector: str, paths: Any) -> None:
        """Attach files through the exact compiled input owned by Head 5."""
        locator = page.locator(selector)
        await self.human_set_input_files_locator(locator, paths)

    async def human_hover(self, page, target_name: str = "", role: str = "", element=None, fallback_selector: str = ""):
        """Move organically over an element without clicking."""
        logger.info(f"Head 5: Hovering target: {target_name or fallback_selector}")
        if element is None:
            if fallback_selector:
                try:
                    element = await page.wait_for_selector(fallback_selector, timeout=2000)
                except Exception:
                    element = await self.adaptive_locate(page, target_name, role)
            else:
                element = await self.adaptive_locate(page, target_name, role)
        if not element:
            raise Exception(f"Failed to locate target element '{target_name}' for hover.")
        box = await element.bounding_box()
        if not box:
            await self._maybe_await(element.hover())
            return
        target_x = box["x"] + box["width"] / 2 + random.uniform(-3, 3)
        target_y = box["y"] + box["height"] / 2 + random.uniform(-3, 3)
        await self._move_mouse_to(page, target_x, target_y)

    async def human_scroll(self, page, x: int = 0, y: int = 250):
        """Scroll using mouse-wheel increments generated by the camouflage profile."""
        x = int(x or 0)
        y = int(y or 0)
        logger.info(f"Head 5: Scrolling with human-like wheel pattern ({x}, {y}).")
        x_offsets = self.generate_scroll_pattern(x)
        y_offsets = self.generate_scroll_pattern(y)
        steps = max(len(x_offsets), len(y_offsets), 1)
        x_offsets.extend([0] * (steps - len(x_offsets)))
        y_offsets.extend([0] * (steps - len(y_offsets)))

        wheel = getattr(getattr(page, "mouse", None), "wheel", None)
        if wheel is None:
            await self._maybe_await(page.evaluate(f"window.scrollBy({x}, {y})"))
            return
        for dx, dy in zip(x_offsets, y_offsets):
            await self._maybe_await(wheel(dx, dy))
            await asyncio.sleep(random.uniform(0.01, 0.04))

    async def _goto_with_bound(self, page, url: str):
        """``page.goto(url)`` with the explicit ``_NAV_GOTO_TIMEOUT_MS`` bound
        (P1.5), AWAITED inside the guard. If the page's goto (or a test-double's
        side_effect) does not accept a ``timeout`` kwarg, fall back to an
        unbounded goto -- for an AsyncMock the TypeError surfaces at AWAIT time,
        not at call time, so the guard must wrap the await, not just the call
        (a synchronous try/except around the call never sees it). Real Playwright
        accepts ``timeout`` so the fallback is test-double-only. Returns the
        awaited response."""
        try:
            return await self._maybe_await(page.goto(url, timeout=_NAV_GOTO_TIMEOUT_MS))
        except TypeError:
            return await self._maybe_await(page.goto(url))

    @staticmethod
    def _with_fragment_of(original: str, normalized: str) -> str:
        """*normalized* with the caller's ``#fragment`` restored.

        `egress.normalize_url` drops the fragment, and this method navigated to
        the normalized URL -- so every deep link was silently flattened to its
        base page. A hash-routed SPA (`#/orders/42`) landed on the app ROOT and
        reported success; a `#section` anchor landed at the top of a long
        document. Not a wall: SILENT WRONGNESS, the navigation "succeeds" and the
        content simply is not the content that was asked for.

        SAFE BY CONSTRUCTION: a fragment is **never sent on the wire** -- it is a
        client-side instruction -- so it cannot participate in any egress
        decision, and the policy stays keyed on the defragged URL exactly as
        before. Everything `normalize_url` does that IS load-bearing (rejecting
        control characters, credentials-in-URL, non-http schemes and invalid
        ports; IDNA-encoding the host) is preserved, because this re-attaches to
        the normalized string rather than reverting to the raw one.

        An empty fragment (`https://ex.com/p#`) names no destination, so no
        stray ``#`` is added.
        """
        try:
            fragment = urlsplit(original).fragment
        except Exception:  # noqa: BLE001 - the policy already validated this URL
            return normalized
        return f"{normalized}#{fragment}" if fragment else normalized

    async def human_navigate(self, page, url: str):
        """Navigate a browser page through the session camouflage profile."""
        logger.info("Head 5: Navigating with camouflaged browser pacing.")
        decision = await self._egress_policy.require(url)
        await self._install_egress_guard(page)
        await asyncio.sleep(random.uniform(0.05, 0.18))
        response = await self._goto_with_bound(page, self._with_fragment_of(url, decision.url))
        await self._verify_browser_response(response, decision)
        await self._drain_response_checks(page)
        await asyncio.sleep(random.uniform(0.03, 0.12))
        # RETURN the response so the caller can check its HTTP status. It was
        # discarded, so _navigate had no way to tell a 404 from a real page and
        # reported every navigation as success (live C19 accepted a 404 body as
        # content). Callers must tolerate None -- some backends/mocks return no
        # response -- so an unknown status is never treated as a failure.
        return response

    async def _install_egress_guard(self, page: Any) -> None:
        page_id = id(page)
        if page_id in self._guarded_pages:
            return
        route_method = getattr(page, "route", None)
        if not callable(route_method):
            raise EgressIndeterminate(
                EgressDecision(
                    False,
                    EgressReason.PEER_MISMATCH,
                    "",
                    detail="browser backend cannot intercept outbound requests",
                )
            )

        async def guard(route: Any, request: Any = None) -> None:
            browser_request = request or getattr(route, "request", None)
            request_url = getattr(browser_request, "url", "")
            try:
                await self._egress_policy.require(str(request_url))
            except EgressDenied as exc:
                self._response_denials.setdefault(page_id, []).append(exc)
                await self._maybe_await(route.abort("blockedbyclient"))
                return
            await self._maybe_await(route.continue_())

        await self._maybe_await(route_method("**/*", guard))
        self._guarded_pages.add(page_id)
        self._response_tasks.setdefault(page_id, set())
        self._response_denials.setdefault(page_id, [])

        on_method = getattr(page, "on", None)
        if callable(on_method):
            def schedule_response_check(response: Any) -> None:
                tasks = self._response_tasks.get(page_id)
                if tasks is None:
                    # A browser backend may deliver a queued response after
                    # ``aclose`` removed this page's lifecycle state. Do not
                    # recreate work for a closed page.
                    return
                task = asyncio.create_task(self._check_observed_response(response))
                tasks.add(task)

                def _on_done(finished: "asyncio.Task[None]") -> None:
                    active_tasks = self._response_tasks.get(page_id)
                    if active_tasks is not None:
                        active_tasks.discard(finished)
                    # This task is fire-and-forget from the caller's
                    # perspective (nobody awaits it directly) -- retrieve any
                    # exception here so it is logged exactly once instead of
                    # surfacing later as "Task exception was never retrieved"
                    # once the task is garbage-collected. `_drain_response_checks`
                    # also gathers still-pending tasks and applies the same
                    # downgrade-to-log treatment; this callback is what
                    # covers a task that finishes (or is never drained)
                    # outside of that call.
                    if finished.cancelled():
                        return
                    exc = finished.exception()
                    if exc is not None:
                        logger.warning(
                            "Head 5: background peer-verification check failed "
                            "(downgraded, not fatal): %s",
                            exc,
                        )

                task.add_done_callback(_on_done)

            on_method("response", schedule_response_check)

    async def _check_observed_response(self, response: Any) -> None:
        response_url = str(getattr(response, "url", ""))
        decision = await self._egress_policy.require(response_url)
        await self._verify_browser_response(response, decision)

    def _peer_unverifiable(self, decision: EgressDecision, detail: str) -> None:
        """Record that the peer could NOT be determined, and let the page live.

        NOT KNOWING where we connected is not the same as knowing we must not.
        These branches observed **nothing** -- they did not observe a forbidden
        destination -- yet each raised `EgressIndeterminate`, which subclasses
        `EgressDenied` and reaches the caller as "Egress policy denied the
        request" -> `BrowserNavigationError`. So a main document that cannot
        report a peer failed to load at all.

        That is not hypothetical. Playwright's signature is
        ``async def server_addr(self) -> Optional[RemoteAddr]`` -- **None is a
        documented normal return** for a response with no ``remoteIPAddress``:
        cache-served and service-worker-served documents, which is how every PWA
        serves its main document. The lookup-failed branch below records having
        seen a raw ``KeyError: 'Response.server_addr'`` in the wild.

        ⚠ THE SECURITY PROPERTY IS THE POSITIVE FINDING, AND IT IS UNTOUCHED.
        `verify_peer` still raises whenever a peer IS reported and IS
        private/loopback/link-local/metadata/reserved -- the browser having been
        steered somewhere it must not go. Its own docstring already draws this
        line for a neighbouring case: a public CDN edge differing from the
        pre-resolved address "is a false positive, not a security finding". An
        ABSENT peer carries strictly less information than a differing public
        one, so refusing it while tolerating that would be incoherent.

        Logged at WARNING, never silently: an unlogged downgrade is how a real
        regression hides. This mirrors the background peer-verification drain in
        this same file, which already downgrades every check failure to a log.
        """
        self._unverified_peers += 1
        logger.warning(
            "Head 5: could not verify the connected peer for %s (%s) -- "
            "continuing, because an undetermined peer is not a forbidden one. "
            "A peer that IS reported and is non-public still fails.",
            decision.url,
            detail,
        )

    async def _verify_browser_response(
        self,
        response: Any,
        decision: EgressDecision,
    ) -> None:
        if response is None:
            return self._peer_unverifiable(
                decision, "browser navigation returned no peer-verifiable response"
            )
        server_addr = getattr(response, "server_addr", None)
        if not callable(server_addr):
            return self._peer_unverifiable(
                decision, "browser backend does not expose the connected peer"
            )
        try:
            address_info = await self._maybe_await(server_addr())
        except EgressIndeterminate:
            raise
        except Exception as exc:  # noqa: BLE001
            return self._peer_unverifiable(
                decision, f"peer address lookup failed ({type(exc).__name__})"
            )
        peer_address = (
            address_info.get("ipAddress")
            if isinstance(address_info, dict)
            else None
        )
        if not peer_address:
            return self._peer_unverifiable(
                decision, "browser response omitted the connected peer address"
            )
        self._egress_policy.verify_peer(decision, str(peer_address))

    async def _drain_response_checks(self, page: Any) -> None:
        """Wait out this page's background peer-verification checks.

        These checks (scheduled per-response by ``_install_egress_guard``'s
        ``response`` listener) run fire-and-forget: a failure here is a
        passive, defense-in-depth signal about a subresource peer, not a
        proactive gate on the request (that gate is ``guard()``, which runs
        *before* the request is sent and whose denials are recorded in
        ``_response_denials`` below). A background check failing here --
        e.g. a same-page CDN/anycast subresource whose peer verification
        raises -- must never crash the primary navigate()/scrape() call
        path; it is downgraded to a log line instead.
        """
        page_id = id(page)
        await asyncio.sleep(0)
        tasks = tuple(self._response_tasks.get(page_id, ()))
        if tasks:
            try:
                # Bounded like aclose(): these checks are passive
                # defense-in-depth, not a gate. A subresource body read that
                # never settles (keepalive/streaming, or a browser page that
                # went idle without ever reaching a quiescent state) must never
                # wedge the primary navigate()/scrape()/probe path -- that hang
                # otherwise stalls mount() indefinitely (the auto-probe hang).
                results = await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=float(
                        getattr(
                            self._config,
                            "probe_response_drain_timeout_seconds",
                            5.0,
                        )
                        or 5.0
                    ),
                )
            except asyncio.TimeoutError:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                logger.warning(
                    "Head 5: background peer-verification did not settle within "
                    "the bounded drain timeout; cancelled %d straggler(s).",
                    sum(1 for task in tasks if not task.done()),
                )
                results = []
            for result in results:
                if isinstance(result, BaseException):
                    logger.warning(
                        "Head 5: background peer-verification check failed "
                        "(downgraded, not fatal): %s",
                        result,
                    )
        denials = self._response_denials.get(page_id, [])
        if denials:
            # A DEAD TRACKER IS NOT AN ATTACK, AND MUST NOT WALL THE PAGE.
            # MEASURED: mounting https://the-internet.herokuapp.com/login raised
            # "Egress policy denied the request" -- while the page itself is 200
            # and `evaluate` returns allowed_public for it. The refused URL was an
            # Optimizely beacon the page fires, denied `dns_failure` because the
            # local resolver could not resolve it. Every recorded sub-request
            # denial was re-raised here, so ANY site carrying a tracker whose host
            # does not resolve (adblocking resolver, corporate DNS, or a tracker
            # that simply died) became unreachable. The vision is explicit that a
            # wall is a DEFECT, never a carve-out.
            #
            # The sub-request was ALREADY aborted by `guard` above, so the page
            # never talks to it either way; the only question is whether to also
            # kill the navigation.
            #
            # THE SECURITY PROPERTY DOES NOT MOVE. What splits the two cases is
            # what the denial PROVES: a blocked address, blocked metadata, TLS
            # downgrade, peer mismatch or cross-origin mutation redirect means the
            # host RESOLVED, to somewhere it must not go -- the SSRF signal, still
            # fatal. A DNS failure or an unparseable URL means the request never
            # left the machine and no boundary was crossed; it says nothing about
            # where the traffic would have gone.
            fatal = [
                denial
                for denial in denials
                if getattr(denial.decision, "reason", None)
                not in _UNREACHABLE_SUBRESOURCE_REASONS
                # ...and a sinkholed tracker is the SAME benign case wearing a
                # different resolver's answer: 0.0.0.0 / :: rather than NXDOMAIN.
                and not _denial_is_a_sinkhole(denial.decision)
            ]
            unreachable = len(denials) - len(fatal)
            if unreachable:
                # Never silent: an unlogged decline is how a capability
                # regression hides for a whole board.
                logger.info(
                    "Head 5: dropped %d unreachable sub-resource request(s) "
                    "(dead tracker / unresolvable host) without failing the page.",
                    unreachable,
                )
            denials[:] = fatal
            if fatal:
                # The FIRST FATAL one, not the first recorded one -- a benign
                # denial arriving earlier must never swallow a real SSRF signal.
                raise denials.pop(0)

    async def aclose(self) -> None:
        """Cancel and join every background peer-verification task this
        instance has scheduled, across every page, with a bounded wait.

        Called from session/SDK teardown so a hung or leaked background
        check (e.g. one awaiting a Playwright call on a page/context that
        has since been closed) can never survive past ``stop()`` or wedge a
        subsequent start()/stop() cycle.
        """
        all_tasks: List[asyncio.Task] = []
        for tasks in self._response_tasks.values():
            all_tasks.extend(tasks)
        for task in all_tasks:
            if not task.done():
                task.cancel()
        if all_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*all_tasks, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Head 5: %d background peer-verification task(s) did not "
                    "join within the bounded aclose() timeout",
                    sum(1 for t in all_tasks if not t.done()),
                )
        self._response_tasks.clear()
        self._response_denials.clear()
        self._guarded_pages.clear()

    def _perlin_jitter(self, x: float, y: float, phase: float) -> Tuple[float, float]:
        """Returns smooth Perlin-noise-based (jx, jy) offsets at the given phase."""
        scale = 0.15
        jx = self._perlin.noise(phase * scale, x * 0.01) * 1.0
        jy = self._perlin.noise(phase * scale + 97.0, y * 0.01) * 1.0
        return (jx, jy)

    def _generate_bezier_path(self, start: Tuple[float, float], end: Tuple[float, float], num_points: int = 25) -> List[Tuple[float, float]]:
        """Generates a natural-looking curve between two points using Bezier calculations with Perlin jitter."""
        x0, y0 = start
        x3, y3 = end

        dx = x3 - x0
        dy = y3 - y0
        dist = math.hypot(dx, dy)

        offset = dist * random.uniform(0.1, 0.3)
        angle = math.atan2(dy, dx)
        perp_angle = angle + math.pi / 2 * random.choice([-1, 1])

        cx1 = x0 + dx * 0.3 + math.cos(perp_angle) * offset
        cy1 = y0 + dy * 0.3 + math.sin(perp_angle) * offset
        cx2 = x0 + dx * 0.7 - math.cos(perp_angle) * offset
        cy2 = y0 + dy * 0.7 - math.sin(perp_angle) * offset

        path = []
        for i in range(num_points):
            t_linear = i / (num_points - 1)
            t = 1 - math.pow(1 - t_linear, 3)

            x = (1-t)**3 * x0 + 3*(1-t)**2 * t * cx1 + 3*(1-t) * t**2 * cx2 + t**3 * x3
            y = (1-t)**3 * y0 + 3*(1-t)**2 * t * cy1 + 3*(1-t) * t**2 * cy2 + t**3 * y3

            jx, jy = self._perlin_jitter(x, y, float(i))

            path.append((x + jx, y + jy))

        return path

    def generate_scroll_pattern(self, total_pixels: int) -> List[int]:
        """Returns a list of scroll offsets using Perlin noise for organic scrolling, summing to total_pixels."""
        if total_pixels == 0:
            return []

        remaining = abs(total_pixels)
        direction = 1 if total_pixels > 0 else -1
        offsets = []
        phase = random.uniform(0, 100)

        while remaining > 0:
            n = self._perlin.noise(phase * 0.3, 0.0)
            normalized = (n + 1.0) / 2.0
            offset = max(1, min(5, int(round(1 + normalized * 4))))
            offset = min(offset, remaining)
            offsets.append(offset * direction)
            remaining -= offset
            phase += 1.0

        return offsets


# ---------------------------------------------------------------------------
# Probe action-permit gate (Task 8) -- the single choke point
# ``hydra_aci.probe.run_probe_loop`` must call before taking ANY action
# during a browser-as-probe pass. Bounded, low-risk actions (navigate,
# expand, paginate, scroll, hover, read-only observation) are permitted;
# anything the mutation-policy suite would classify as consequential
# (mutating/destructive/financial/authentication) is refused outright, no
# matter how promising the resulting API surface might look. This is a pure,
# side-effect-free decision function -- it never touches a page itself.
# ---------------------------------------------------------------------------

#: Action *kinds* (not tool/capability names) the probe loop may take on its
#: own initiative while exploring an unknown surface.
PROBE_PERMITTED_ACTIONS = frozenset(
    {"navigate", "observe", "expand", "paginate", "scroll", "hover"}
)

#: Side-effect labels (mirrors ``hydra_aci.side_effects._EXPLICIT_EFFECTS``
#: keys) that must never be auto-triggered during a probe, regardless of
#: which action kind carries them.
_PROBE_FORBIDDEN_SIDE_EFFECTS = frozenset(
    {
        "mutating",
        "mutation",
        "write",
        "remote_mutation",
        "browser_mutation",
        "destructive",
        "financial",
        "authentication",
        "auth",
    }
)


def is_probe_action_permitted(action: str, side_effect: Optional[str] = None) -> bool:
    """Return whether ``action`` may be taken automatically during a probe.

    Args:
        action: The bounded action *kind* the probe loop is about to take
            (e.g. ``"navigate"``, ``"expand"``, ``"paginate"``). Never a
            capability/tool name.
        side_effect: The side-effect label (if known) of whatever the action
            would trigger (e.g. a capability's ``side_effect`` field). When
            this indicates a mutating/destructive/financial/authentication
            operation the action is refused even if its *kind* would
            otherwise be permitted.

    Returns:
        ``True`` only when ``action`` is one of :data:`PROBE_PERMITTED_ACTIONS`
        and ``side_effect`` (if given) is not one of the forbidden labels.
    """
    if side_effect is not None:
        normalized = str(side_effect).strip().lower().replace("-", "_").replace(" ", "_")
        if normalized in _PROBE_FORBIDDEN_SIDE_EFFECTS:
            return False
    return str(action or "").strip().lower() in PROBE_PERMITTED_ACTIONS


# ---------------------------------------------------------------------------
# Fingerprint profile helper — exposes per-session derived values for
# introspection, testing, and cross-component coordination.
# ---------------------------------------------------------------------------

class FingerprintProfile:
    """Derives and exposes all per-session fingerprint values from a seed.

    This is the Python-side mirror of the JavaScript injected by
    ``hydra_aci.enclave.build_stealth_scripts()``.  Use it for testing that
    the enclave scripts carry the expected values, or for passing derived
    state to other heads.

    Parameters
    ----------
    seed:
        Integer seed.  If ``None``, a fresh random seed is chosen.
    """

    # These must stay in sync with the constants in enclave.py.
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
    _HW_CONCURRENCY_OPTIONS = [2, 4, 6, 8, 12, 16]
    _DEVICE_MEMORY_OPTIONS = [2, 4, 8]
    _SCREEN_PROFILES = [
        (1280, 720,  1280, 800),
        (1366, 768,  1366, 728),
        (1440, 900,  1440, 877),
        (1536, 864,  1536, 824),
        (1920, 1080, 1920, 1040),
        (1280, 800,  1280, 800),
    ]

    def __init__(self, seed: Optional[int] = None):
        if seed is None:
            seed = random.getrandbits(48)
        self.seed: int = seed
        rng = random.Random(seed)

        self.canvas_r: int = rng.randint(1, 5)
        self.canvas_g: int = rng.randint(1, 5)
        self.canvas_b: int = rng.randint(1, 5)

        gpu_index = rng.randint(0, len(self._WEBGL_GPU_PROFILES) - 1)
        self.webgl_vendor: str = self._WEBGL_GPU_PROFILES[gpu_index][0]
        self.webgl_renderer: str = self._WEBGL_GPU_PROFILES[gpu_index][1]

        self.audio_noise: float = rng.uniform(1e-7, 9e-7)

        self.hw_concurrency: int = rng.choice(self._HW_CONCURRENCY_OPTIONS)
        self.device_memory: int = rng.choice(self._DEVICE_MEMORY_OPTIONS)

        sw, sh, saw, sah = rng.choice(self._SCREEN_PROFILES)
        self.screen_width: int = sw
        self.screen_height: int = sh
        self.screen_avail_width: int = saw
        self.screen_avail_height: int = sah

    def is_internally_consistent(self) -> bool:
        """Return True if all derived values are within expected ranges."""
        ok = True
        ok = ok and (1 <= self.canvas_r <= 5)
        ok = ok and (1 <= self.canvas_g <= 5)
        ok = ok and (1 <= self.canvas_b <= 5)
        ok = ok and bool(self.webgl_vendor)
        ok = ok and bool(self.webgl_renderer)
        ok = ok and (1e-7 <= self.audio_noise <= 9e-7)
        ok = ok and (self.hw_concurrency in self._HW_CONCURRENCY_OPTIONS)
        ok = ok and (self.device_memory in self._DEVICE_MEMORY_OPTIONS)
        ok = ok and (self.screen_width > 0 and self.screen_height > 0)
        return ok

    def derived_values(self) -> Dict[str, Any]:
        """Return seed-derived fingerprint values without exposing the seed."""
        canvas_key = f"{self.canvas_r}:{self.canvas_g}:{self.canvas_b}"
        audio_key = f"{self.audio_noise:.2e}"
        return {
            "webgl_vendor": self.webgl_vendor,
            "webgl_renderer": self.webgl_renderer,
            "hardware_concurrency": self.hw_concurrency,
            "device_memory": self.device_memory,
            "screen": {
                "width": self.screen_width,
                "height": self.screen_height,
                "avail_width": self.screen_avail_width,
                "avail_height": self.screen_avail_height,
                "color_depth": 24,
                "pixel_depth": 24,
            },
            "canvas_noise_hash": hashlib.sha256(canvas_key.encode("utf-8")).hexdigest(),
            "audio_noise_hash": hashlib.sha256(audio_key.encode("utf-8")).hexdigest(),
        }

    def profile_id(self) -> str:
        """Return a stable report identifier derived from public profile values."""
        payload = json.dumps(
            self.derived_values(),
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_report(
        self,
        *,
        backend: str = "chromium",
        scripts_applied: bool = True,
        base_script_count: int = 4,
        fingerprint_script_count: int = 8,
        languages_script_applied: bool = True,
    ) -> Dict[str, Any]:
        """Return a redaction-safe H5 fingerprint consistency report."""
        coverage = {
            "navigator_webdriver": scripts_applied,
            "permissions": scripts_applied,
            "webrtc": scripts_applied,
            "navigator_hardware": scripts_applied,
            "plugins_mime_types": scripts_applied,
            "screen_metrics": scripts_applied,
            "webgl": scripts_applied,
            "canvas": scripts_applied,
            "audio": scripts_applied,
            "chrome_runtime": scripts_applied,
            "function_tostring": scripts_applied,
            "languages": languages_script_applied,
        }
        return {
            "head": "H5",
            "backend": backend,
            "profile_id": self.profile_id(),
            "seed_redacted": True,
            "scripts_applied": scripts_applied,
            "script_counts": {
                "base": base_script_count if scripts_applied else 0,
                "fingerprint": fingerprint_script_count if scripts_applied else 0,
                "languages": 1 if languages_script_applied else 0,
            },
            "coverage": coverage,
            "derived_values": self.derived_values(),
            "internally_consistent": self.is_internally_consistent(),
        }

    def __repr__(self) -> str:
        return (
            f"FingerprintProfile(seed=<redacted>, profile_id={self.profile_id()!r}, "
            f"gpu={self.webgl_vendor!r}, "
            f"hw_concurrency={self.hw_concurrency}, "
            f"device_memory={self.device_memory}, "
            f"screen={self.screen_width}x{self.screen_height})"
        )
