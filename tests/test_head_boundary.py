"""H7->H5 write-boundary gate (grep-style).

Head 7 (``HitlRouter``) owns the *intent* of every challenge-resolution DOM
effect -- captcha-token injection, operator-OTP fill, TOTP fill+submit -- but
must perform ZERO page writes itself. The actual DOM mutations are delegated to
Head 5 (``BiometricCamouflage``): ``inject_captcha_token`` (the relocated
captcha-token ``page.evaluate`` payloads), ``human_type`` (OTP / TOTP typing),
and ``human_move_and_click`` (TOTP submit).

This test source-scans ``head7_router.py`` to prove no write call survives:
- no ``.fill(`` (page.fill / element.fill)
- no ``.click(`` (element.click / page.click)
- none of the DOM-mutation markers that made up the captcha injection payloads
  (``innerHTML``, ``dispatchEvent``, and the three captcha response-field names)

Read-only observation via ``page.query_selector`` and value-returning
``page.evaluate`` (the reCAPTCHA-v3 script probe and the two solver ``site_key``
reads) is explicitly allowed -- detection/observation is not a write.

The mirror assertion confirms the write seam now lives in Head 5.
"""

from __future__ import annotations

import inspect

import hydra_aci.heads.head5_camouflage as head5
import hydra_aci.heads.head7_router as head7


def _source(module) -> str:
    return inspect.getsource(module)


# ---------------------------------------------------------------------------
# H7 must contain no page write calls.
# ---------------------------------------------------------------------------

def test_head7_router_has_no_dom_write_calls():
    src = head7.__file__
    with open(src, "r", encoding="utf-8") as fh:
        text = fh.read()

    forbidden = {
        ".fill(": "page.fill / element.fill is a DOM write; delegate to H5.human_type",
        ".click(": "element.click / page.click is a DOM write; delegate to H5.human_move_and_click",
        "innerHTML": "innerHTML mutation belongs to H5.inject_captcha_token",
        "dispatchEvent": "event dispatch mutation belongs to H5.inject_captcha_token",
        "cf-turnstile-response": "captcha response-field write belongs to H5.inject_captcha_token",
        "h-captcha-response": "captcha response-field write belongs to H5.inject_captcha_token",
        "g-recaptcha-response": "captcha response-field write belongs to H5.inject_captcha_token",
    }
    hits = {needle: why for needle, why in forbidden.items() if needle in text}
    assert not hits, (
        "head7_router.py must perform NO page write calls -- found forbidden "
        f"write markers: {hits}"
    )


def test_head7_still_reads_for_detection():
    """The read-only observation path must survive (detection is not a write)."""
    text = _source(head7)
    # detect_challenge / solvers still observe via query_selector + value reads.
    assert "query_selector" in text
    assert "page.evaluate" in text  # value-returning reads (v3 probe, site_key)


# ---------------------------------------------------------------------------
# H5 owns the relocated write seam.
# ---------------------------------------------------------------------------

def test_head5_owns_captcha_injection_seam():
    assert hasattr(head5.BiometricCamouflage, "inject_captcha_token")
    inject_src = inspect.getsource(head5.BiometricCamouflage.inject_captcha_token)
    # The relocated mutation payloads now live in H5, verbatim.
    assert "innerHTML" in inject_src
    assert "dispatchEvent" in inject_src
    assert "cf-turnstile-response" in inject_src
    assert "h-captcha-response" in inject_src
    assert "g-recaptcha-response" in inject_src


def test_head7_inject_solution_delegates_and_fails_closed():
    """_inject_solution must route through the H5 seam and never write directly."""
    inject_src = inspect.getsource(head7.HitlRouter._inject_solution)
    assert "inject_captcha_token" in inject_src
    # No actual evaluate *call* (the prose docstring may still mention it).
    assert "page.evaluate(" not in inject_src
    assert ".evaluate(" not in inject_src
