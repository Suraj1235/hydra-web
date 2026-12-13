"""The ladder must not accept a JS-only SPA shell as a successful static fetch.

Hydra is BUILT to escalate to the browser rung when a page is JS-rendered. That
escalation never fires on a modern SPA, so the run answers from navigation chrome.
Live: a Kayak fare goal returned "the fare results list never rendered into the
retrievable content" with browser_launched=False.

Root cause: in `FetchLadder._looks_like_spa`, EVERY framework/script-heavy
heuristic is gated on `len(visible) < 400`, and modern SPAs ship far more chrome
than that. Measured on the real pages captured in ./fixtures:

    page                     html      visible   ratio    marker
    kayak.co.in flights   1,540,950     2,373   0.0015    id="root"    (React)
    cleartrip results       322,428    10,105   0.0313    id="__next"  (Next.js)
    books.toscrape SSR       51,274     1,863   0.0363    none
    developer.mozilla SSR   172,683    10,640   0.0616    none
    news.ycombinator SSR     34,541     4,167   0.1206    none

Absolute visible length CANNOT separate them -- cleartrip has MORE text than
books.toscrape, yet one is a shell and the other is the whole page. A framework
mount marker combined with a low visible/html RATIO does, and no server-rendered
page above carries a marker.

These fixtures are REAL captured HTML, deterministically trimmed, and each was
verified to produce the same verdict as the untrimmed page. An earlier attempt at
this used hand-built shells and passed BEFORE any change -- a false green, because
a synthetic shell trips a different heuristic than real HTML. Do not replace them
with synthetic markup.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.data.fetch_ladder import FetchLadder

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _ladder() -> FetchLadder:
    try:
        return FetchLadder(HydraConfig())
    except TypeError:
        return FetchLadder()


def _html(name: str) -> str:
    return (FIXTURES / f"{name}.html").read_text(encoding="utf-8", errors="replace")


def test_a_real_spa_shell_is_detected():
    """A real captured Next.js shell: nav chrome present, mount EMPTY.

    Only cleartrip is kept as a fixture. A kayak capture was DISCARDED: trimming
    it to a committable size dropped the `id="root"` marker, so it reproduced the
    verdict for the wrong reason -- a fixture that agrees by accident is worse
    than none. Live kayak is verified by hand instead, and is detected after this
    change (1,540,950 bytes of html for 2,373 visible chars).
    """
    assert _ladder()._looks_like_spa(_html("cleartrip_spa_shell")) is True, (
        "the static rung accepted a JS shell, so the browser rung is never "
        "reached and the run answers from navigation menus"
    )


@pytest.mark.parametrize("name", ["books_ssr", "mdn_ssr", "hn_ssr"])
def test_real_server_rendered_pages_are_never_flagged(name: str):
    """These currently pass browserlessly and MUST keep doing so -- forcing a
    browser on them would cost a browser launch per read for nothing."""
    assert _ladder()._looks_like_spa(_html(name)) is False, (
        f"{name}: a server-rendered page was mis-flagged as a shell"
    )


def test_the_original_empty_shell_still_detected():
    assert _ladder()._looks_like_spa('<html><body><div id="root"></div></body></html>') is True


def test_empty_html_still_detected():
    assert _ladder()._looks_like_spa("") is True
    assert _ladder()._looks_like_spa(None) is True
