from __future__ import annotations

import base64
from typing import Any, Optional

from .models import ChallengeDescriptor, ChallengeKind, DetectionResult, DetectionStatus


#: Provenance-only signals emitted by ``_SNAPSHOT_JS`` when a vendor's
#: *background* integration is present but no challenge surface is rendered
#: (e.g. ``<script src="https://js.datadome.co/tags.js">`` on a page that served
#: full content). They record WHAT the page carries; they are never a wall, and
#: :meth:`ChallengeDetector.from_snapshot` drops them before classification so a
#: later mapping entry cannot silently re-block the background case.
_BACKGROUND_SIGNALS = frozenset(
    {
        "arkose-background",
        "geetest-background",
        "aws-waf-background",
        "datadome-background",
        "cloudflare-background",
    }
)


_SNAPSHOT_JS = r"""
() => {
  const q = (selector) => document.querySelector(selector);
  const scriptElements = Array.from(document.scripts || []);
  const scripts = scriptElements.map((s) => s.src || '').join(' ');
  const inlineScripts = scriptElements.map((s) => s.textContent || '').join(' ').slice(0, 250000);
  const html = (document.documentElement && document.documentElement.innerHTML || '').slice(0, 500000);
  const source = html + ' ' + scripts + ' ' + inlineScripts;
  const text = (document.body && document.body.innerText || '').slice(0, 10000).toLowerCase();
  const signals = [];
  const add = (name, yes) => { if (yes && !signals.includes(name)) signals.push(name); };
  const isVisible = (el) => {
    if (!el) return false;
    if (el.type === 'hidden') return false;
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const qVisible = (sel) => {
    for (const el of document.querySelectorAll(sel)) { if (isVisible(el)) return el; }
    return null;
  };

  const recaptchaWidget = q('.g-recaptcha,#g-recaptcha,iframe[src*="recaptcha"]');
  const recaptchaScript = /recaptcha\/(api|enterprise)\.js/i.test(scripts);
  const recaptchaRender = scripts.match(/[?&]render=([^&\s]+)/i);
  const recaptchaExecute = source.match(/grecaptcha(?:\.enterprise)?\.execute\(\s*['"]([^'"]+)['"][\s\S]{0,500}?action\s*:\s*['"]([^'"]+)['"]/i);
  const enterprise = /recaptcha\/enterprise\.js/i.test(scripts) || !!(window.grecaptcha && window.grecaptcha.enterprise);
  // Invariant 14 (challenge precision): a reCAPTCHA WALL exists only when a
  // challenge surface is actually RENDERED and blocking -- a visible v2 anchor
  // iframe or an open puzzle (a visible bframe). Invisible reCAPTCHA -- a
  // .grecaptcha-badge, an empty placeholder, or just the api.js script -- runs
  // in the background and gates only a submit
  // ACTION (which the post-action checkpoint re-detects as a visible wall if it
  // truly surfaces). It must NOT wall off reading/filling the page: countless
  // real forms (e.g. KFF's subsidy calculator) sit freely fillable behind an
  // invisible badge, and blocking on mere presence refused them with 0 steps.
  const recaptchaAnchorVisible = !!qVisible('iframe[src*="recaptcha"][src*="anchor"]');
  const recaptchaBframeVisible = !!qVisible('iframe[src*="recaptcha"][src*="bframe"]');
  const recaptchaWall = recaptchaAnchorVisible || recaptchaBframeVisible;
  const recaptchaBackground = !recaptchaWall && (
    recaptchaScript || !!q('iframe[src*="recaptcha"]') || !!q('.grecaptcha-badge') || !!recaptchaExecute
  );
  add('recaptcha-v2', recaptchaWall);
  add('recaptcha-v3', recaptchaBackground);  // provenance only -- non-blocking (see from_snapshot)
  add('recaptcha-enterprise', enterprise);
  // Invariant 14: hCaptcha is a WALL only when a challenge surface is actually
  // rendered and visible -- a VISIBLE hcaptcha iframe (the checkbox/puzzle
  // widget). A bare `.h-captcha` placeholder div (empty, no iframe), a
  // data-* attribute, or just the api.js script is a dormant/invisible widget
  // that gates only a later submit, and blocking on it refused freely usable
  // pages (e.g. Wikipedia's sandbox edit form carries an empty `.h-captcha`
  // placeholder yet is fully editable -- C15 was refused on that alone).
  const hcaptchaVisible = !!qVisible('iframe[src*="hcaptcha"]')
    || (isVisible(q('.h-captcha')) && !!q('.h-captcha iframe'));
  add('hcaptcha', hcaptchaVisible);
  const turnstileWidget = q('.cf-turnstile,[data-cf-turnstile]');
  const turnstileResponse = q(
    'input[name="cf-turnstile-response"],textarea[name="cf-turnstile-response"]'
  );
  const turnstileVisible = !!qVisible(
    'iframe[src*="challenges.cloudflare.com"],iframe[src*="turnstile"]'
  );
  // Explicit rendering creates the response sink before a token is available.
  // That unresolved widget contract is a real gate even when a synthetic or
  // still-loading fixture has not given its container measurable height. A
  // bare placeholder or loaded library remains non-blocking.
  const turnstileUnresolved = !!(
    turnstileWidget
    && turnstileResponse
    && !String(turnstileResponse.value || '').trim()
  );
  add('turnstile', turnstileVisible || turnstileUnresolved);
  // Invariant 14 (challenge precision), extended to the vendor families that
  // were still classified by a bare SOURCE SUBSTRING with no visibility gate.
  // A vendor's NAME in the page source is NOT a wall. `html` here is ~500 KB of
  // innerHTML plus every <script src> and ~250 KB of inline script, so the old
  // tests fired on (a) the vendor's BACKGROUND tag -- `js.datadome.co/tags.js`
  // ships on pages that serve a full 200 with complete content -- and (b) any
  // page that merely MENTIONS the vendor: a consent-manager vendor list, a
  // privacy policy, a blog post. That manufactured an UNRECOVERABLE wall: a
  // blocking kind is success:False, none of these five has an auto-solver (the
  // auto-solve set is {recaptcha, hcaptcha, turnstile}), and the checkpoint
  // re-detects the same substring on the same page at the next pre-action check
  // -- including `navigate`'s own -- so the session cannot even leave the page
  // that trapped it. It also reported hydra_blocked about sites that admitted
  // us, silently corrupting every measurement taken on them.
  //
  // Same split the three hardened siblings above already use: a WALL is a
  // challenge surface actually RENDERED and VISIBLE from the vendor's challenge
  // origin; mere presence is recorded as `<vendor>-background`, which is
  // provenance only -- `from_snapshot` never maps a -background signal to a
  // kind, so it can never block. If the challenge truly surfaces later (after a
  // submit), the post-action checkpoint re-detects it as a visible wall.
  const arkoseWall = !!qVisible('iframe[src*="arkoselabs"],iframe[src*="funcaptcha"]');
  const arkosePresent = /arkoselabs|funcaptcha/i.test(scripts + html);
  add('arkose', arkoseWall);
  add('arkose-background', !arkoseWall && arkosePresent);

  // GeeTest renders a named panel/holder/box; the source match now only picks
  // WHICH protocol version a rendered panel belongs to.
  const geetestWall = !!qVisible(
    '.geetest_holder,.geetest_panel,.geetest_box,.geetest_widget,.geetest_captcha,iframe[src*="geetest"]'
  );
  const geetestV4Source = /initGeetest4|geetest\/v4|gcaptcha4/i.test(html + scripts);
  const geetestPresent = /initGeetest|geetest/i.test(html + scripts);
  add('geetest-v4', geetestWall && geetestV4Source);
  add('geetest-v3', geetestWall && !geetestV4Source);
  add('geetest-background', !geetestWall && geetestPresent);

  // AWS WAF: the jsapi/token script is a background integration on ordinary
  // pages; the CAPTCHA is a rendered container.
  const awsPresent = /awswaf|captcha\.aws|token\.awswaf/i.test(html + scripts)
    || !!(window.gokuProps && typeof window.gokuProps === 'object');
  const awsWall = !!qVisible('iframe[src*="awswaf"],iframe[src*="captcha.aws"]')
    || (awsPresent && !!qVisible('#captcha-container,[id*="awswaf"],[class*="awswaf"]'));
  add('aws-waf', awsWall);
  add('aws-waf-background', !awsWall && awsPresent);

  // DataDome: the challenge is served either as a frame from the challenge
  // origin or as the top-level document ON that origin. Its tag script is not.
  const datadomeHost = /(^|\.)captcha-delivery\.com$/i.test(location.hostname || '');
  const datadomeWall = datadomeHost
    || !!qVisible('iframe[src*="captcha-delivery.com"],iframe[src*="datadome"]')
    || !!qVisible('#datadome-captcha,.datadome-captcha');
  const datadomePresent = /datadome|captcha-delivery\.com/i.test(html + scripts);
  add('datadome', datadomeWall);
  add('datadome-background', !datadomeWall && datadomePresent);

  // Cloudflare MANAGED interstitial: `window._cf_chl_opt` is injected only by
  // the challenge platform, so it stands alone. The body-text phrase must not:
  // "just a moment" and "checking your browser" are ordinary English and walled
  // freely readable pages whose own copy happened to contain them. Require the
  // challenge platform to be present alongside the phrase.
  const cfPlatform = /\/cdn-cgi\/challenge-platform\//i.test(scripts + html)
    || !!q('#challenge-form,#challenge-running,#cf-challenge-running,.cf-browser-verification');
  const cloudflareManaged = !!window._cf_chl_opt
    || (cfPlatform && /just a moment|checking your browser|verifying you are human/.test(text));
  add('cloudflare-managed', cloudflareManaged);
  add('cloudflare-background', !cloudflareManaged && cfPlatform);

  // Invariant 14: a 3-D Secure step is a wall only once its ACS frame is
  // actually RENDERED. Checkout pages routinely pre-create a 0x0 / display:none
  // ACS frame that gates nothing yet, and `iframe[src*="3ds"]` is a loose
  // substring; the post-action checkpoint catches the frame the moment it
  // surfaces.
  add('3d-secure', !!qVisible('iframe[src*="3dsecure"],iframe[src*="3ds"],iframe[name*="tds"],iframe[title*="3D Secure"]'));
  add('webauthn', !!qVisible('[autocomplete~="webauthn"]'));
  // Invariant 14: a challenge is NEVER inferred from a field-name/id substring
  // (token/otp/mfa/totp) -- those match benign fields (a CSRF ``token`` hidden
  // input, a search box) and produced false MFA walls. Only the real semantic
  // signal counts: a VISIBLE one-time-code input (the HTML standard OTP
  // autofill marker). Explicit login TOTP/SMS is handled by auth/sessions.py
  // (TotpField), not this navigation-wall detector.
  add('mfa-otp', !!qVisible('input[autocomplete="one-time-code"]'));
  add('image-captcha', !!qVisible('img[src*="captcha"],img[id*="captcha"],img[class*="captcha"]'));

  const widget = q('.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey]');
  const iframe = q('iframe[src*="recaptcha"],iframe[src*="hcaptcha"],iframe[src*="arkose"],iframe[src*="funcaptcha"]');
  const iframeSrc = iframe && iframe.getAttribute('src') || '';
  const keyMatch = iframeSrc.match(/[?&](?:k|sitekey|public_key)=([^&]+)/i);
  const geetest = q('[data-gt],[data-challenge],[data-captcha-id]');
  const geetestV4Id = source.match(/captchaId\s*[:=]\s*['"]([^'"]+)['"]/i);
  const geetestGt = source.match(/(?:^|[,{\s])gt\s*[:=]\s*['"]([^'"]+)['"]/i);
  const geetestChallenge = source.match(/challenge\s*[:=]\s*['"]([^'"]+)['"]/i);
  const arkoseFrame = q('iframe[src*="arkoselabs"],iframe[src*="funcaptcha"]');
  const arkoseSrc = arkoseFrame && arkoseFrame.getAttribute('src') || '';
  const arkoseKey = arkoseSrc.match(/[?&](?:pk|public_key)=([^&]+)/i);
  const arkoseBlob = source.match(/(?:blob|data-blob)\s*[:=]\s*['"]([^'"]+)['"]/i);
  const datadomeFrame = q('iframe[src*="captcha-delivery.com"],iframe[src*="datadome"]');
  const awsScripts = scriptElements.map((s) => s.src || '').filter((src) => /awswaf|captcha\.aws/i.test(src));
  const awsConfig = (window.gokuProps && typeof window.gokuProps === 'object') ? window.gokuProps : {};
  const image = qVisible('img[src*="captcha"],img[id*="captcha"],img[class*="captcha"]');
  return {
    url: location.href,
    signals,
    siteKey: widget && widget.getAttribute('data-sitekey') || (keyMatch && decodeURIComponent(keyMatch[1])) || (recaptchaExecute && recaptchaExecute[1]) || (recaptchaRender && decodeURIComponent(recaptchaRender[1])) || null,
    action: widget && widget.getAttribute('data-action') || (recaptchaExecute && recaptchaExecute[2]) || null,
    invisible: !!(widget && widget.getAttribute('data-size') === 'invisible') || signals.includes('recaptcha-v3'),
    cData: widget && (widget.getAttribute('data-cdata') || widget.getAttribute('data-c-data')) || null,
    chlPageData: widget && widget.getAttribute('data-chl-page-data') || null,
    rqdata: widget && widget.getAttribute('data-rqdata') || null,
    publicKey: widget && widget.getAttribute('data-pkey') || (arkoseKey && decodeURIComponent(arkoseKey[1])) || (keyMatch && decodeURIComponent(keyMatch[1])) || null,
    blob: widget && widget.getAttribute('data-blob') || (arkoseBlob && arkoseBlob[1]) || null,
    gt: geetest && geetest.getAttribute('data-gt') || (geetestGt && geetestGt[1]) || null,
    challenge: geetest && geetest.getAttribute('data-challenge') || (geetestChallenge && geetestChallenge[1]) || null,
    captchaId: geetest && (geetest.getAttribute('data-captcha-id') || geetest.getAttribute('data-captchaid')) || (geetestV4Id && geetestV4Id[1]) || null,
    websiteKey: awsConfig.key || awsConfig.websiteKey || null,
    iv: awsConfig.iv || null,
    context: awsConfig.context || null,
    challengeScript: awsConfig.challengeScript || awsScripts.find((src) => /challenge/i.test(src)) || null,
    captchaScript: awsConfig.captchaScript || awsScripts.find((src) => /captcha/i.test(src)) || null,
    jsapi: awsConfig.jsapi || awsScripts[0] || null,
    captchaUrl: datadomeFrame && datadomeFrame.getAttribute('src') || null,
    userAgent: navigator.userAgent || null,
    html: cloudflareManaged ? html : null,
    imageSelector: image ? (image.id ? '#' + CSS.escape(image.id) : 'img[src*="captcha"]') : null
  };
}
"""


class ChallengeDetector:
    """Read-only browser challenge classifier used by Head 7."""

    _PARAMETER_KEYS = (
        "cData",
        "chlPageData",
        "rqdata",
        "blob",
        "gt",
        "challenge",
        "captchaId",
        "websiteKey",
        "iv",
        "context",
        "jsapi",
        "captchaUrl",
        "imageSelector",
        "body",
        "minScore",
        "userAgent",
        "challengeScript",
        "captchaScript",
        "html",
    )

    async def detect(self, page: Any) -> DetectionResult:
        """§2A.8 / S9 tristate typed detection -- one snapshot pass reported as
        a THREE-way verdict so Head 7 can *trust* a real CLEAR instead of always
        running a broad selector fallback:

        - ``PRESENT``       -- the snapshot ran and a real blocking signal was
          found (visibility-gated in ``_SNAPSHOT_JS``); carries the descriptor.
        - ``CLEAR``         -- the snapshot ran and found NO blocking signal;
          trusted, so the router runs no fallback (invariant 14: a benign
          field-name remnant -- a hidden CSRF ``token``, an ``otp`` search box
          -- must never be read as a challenge).
        - ``INDETERMINATE`` -- the snapshot could not run (a minimal adapter
          whose ``evaluate`` returned a non-dict or raised); the router keeps
          its narrowed compatibility selector fallback.
        """
        try:
            snapshot = await page.evaluate(_SNAPSHOT_JS)
        except Exception:
            return DetectionResult(status=DetectionStatus.INDETERMINATE)
        if not isinstance(snapshot, dict):
            return DetectionResult(status=DetectionStatus.INDETERMINATE)
        if not snapshot.get("url"):
            snapshot["url"] = str(getattr(page, "url", "") or "")
        if "image-captcha" in snapshot.get("signals", []):
            selector = snapshot.get("imageSelector")
            query_selector = getattr(page, "query_selector", None)
            if selector and callable(query_selector):
                try:
                    image = await query_selector(str(selector))
                    screenshot = getattr(image, "screenshot", None)
                    if callable(screenshot):
                        body = await screenshot()
                        if isinstance(body, (bytes, bytearray)) and len(body) <= 2_000_000:
                            snapshot["body"] = base64.b64encode(bytes(body)).decode("ascii")
                except Exception:
                    pass
        descriptor = self.from_snapshot(snapshot)
        if descriptor is not None:
            return DetectionResult(status=DetectionStatus.PRESENT, descriptor=descriptor)
        return DetectionResult(status=DetectionStatus.CLEAR)

    async def describe(self, page: Any) -> Optional[ChallengeDescriptor]:
        """Byte-compatible ``(descriptor | None)`` wrapper over :meth:`detect`:
        the descriptor for a ``PRESENT`` verdict, ``None`` for ``CLEAR`` or
        ``INDETERMINATE`` (a caller that only needs "is there a challenge"
        cannot distinguish the two; use :meth:`detect` when the CLEAR vs
        INDETERMINATE distinction matters, e.g. the router fallback gate)."""
        result = await self.detect(page)
        return result.descriptor

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any]) -> Optional[ChallengeDescriptor]:
        signals = {
            str(value).lower() for value in snapshot.get("signals", [])
        } - _BACKGROUND_SIGNALS
        kind: Optional[ChallengeKind] = None
        enterprise = "recaptcha-enterprise" in signals

        if "recaptcha-v3" in signals:
            kind = ChallengeKind.RECAPTCHA_ENTERPRISE_V3 if enterprise else ChallengeKind.RECAPTCHA_V3
        elif "recaptcha-v2" in signals:
            kind = ChallengeKind.RECAPTCHA_ENTERPRISE_V2 if enterprise else ChallengeKind.RECAPTCHA_V2
        else:
            mapping = (
                ("cloudflare-managed", ChallengeKind.CLOUDFLARE_MANAGED),
                ("hcaptcha", ChallengeKind.HCAPTCHA),
                ("turnstile", ChallengeKind.TURNSTILE),
                ("arkose", ChallengeKind.ARKOSE),
                ("geetest-v4", ChallengeKind.GEETEST_V4),
                ("geetest-v3", ChallengeKind.GEETEST_V3),
                ("aws-waf", ChallengeKind.AWS_WAF),
                ("datadome", ChallengeKind.DATADOME),
                ("image-captcha", ChallengeKind.IMAGE_TO_TEXT),
                ("webauthn", ChallengeKind.WEBAUTHN),
                ("mfa-totp", ChallengeKind.MFA_TOTP),
                ("mfa-otp", ChallengeKind.MFA_OTP),
                ("3d-secure", ChallengeKind.THREE_DS),
            )
            for signal, candidate in mapping:
                if signal in signals:
                    kind = candidate
                    break

        if kind is None:
            return None

        parameters = {
            key: snapshot[key]
            for key in cls._PARAMETER_KEYS
            if snapshot.get(key) not in (None, "", [], {})
        }
        site_key = snapshot.get("siteKey") or snapshot.get("websiteKey")
        if kind is ChallengeKind.ARKOSE:
            site_key = snapshot.get("publicKey") or site_key
        return ChallengeDescriptor(
            kind=kind,
            page_url=str(snapshot.get("url") or ""),
            site_key=str(site_key) if site_key else None,
            action=str(snapshot.get("action")) if snapshot.get("action") else None,
            enterprise=enterprise,
            invisible=bool(snapshot.get("invisible") or "recaptcha-v3" in signals),
            proxy_required=kind in {
                ChallengeKind.DATADOME,
                ChallengeKind.CLOUDFLARE_MANAGED,
            },
            parameters=parameters,
        )
