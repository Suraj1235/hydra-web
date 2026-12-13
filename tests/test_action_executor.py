"""WS2: ActionExecutor read-path extensions on top of the consolidated
hydra_aci.text_scoring core.

The WS0 IDF regression net lives in tests/test_search_text_payload_idf.py and
must keep passing unmodified; this file adds the consolidation-specific and
40k-bypass-narrowing cases.
"""
from __future__ import annotations

import json

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.text_scoring import PROMPT_RENDER_WINDOW


def test_search_text_payload_uses_canonical_stopwords():
    """After consolidation, _search_text_payload tokenizes via the SHARED
    canonical stopword list (hydra_aci.text_scoring.GROUNDING_STOPWORDS), not the
    old tiny local ("the","a","of",...) list. A query of only canonical
    stopwords (e.g. "page content value") therefore has NO usable tokens and
    falls back to the bounded head -- proving the lists were unified."""
    lines = [f"row {i} some distinctive datum {i}" for i in range(8)]
    text = "\n".join(lines)
    # Every token here IS a canonical grounding stopword (page/content/value) and
    # would NOT have been dropped by the old local stoplist.
    hits = ActionExecutor._search_text_payload(text, "page content value", limit=3)
    values = [h["value"] for h in hits]
    # Head fallback: first `limit` lines in reading order (not a ranked subset).
    assert values == lines[:3]


def test_search_text_payload_typed_price_line_survives_flood():
    """A price-typed goal force-keeps the $ line VERBATIM even buried in a flood
    of higher-frequency lexical matches with no price."""
    flood = "\n".join(f"product listing item card {i}" for i in range(40))
    price = "Item SKU-42 product listing price: $19.99"
    text = flood + "\n" + price + "\n" + flood
    hits = ActionExecutor._search_text_payload(text, "what is the product price", limit=10)
    values = [h["value"] for h in hits]
    assert any("$19.99" in v for v in values), "typed price line dropped by the top-N cut"


# --- WS2(c): the 40k full-return bypass narrowing ---------------------------
# A direct-fetch STRING payload with a query used to be returned IN FULL up to
# 40k chars. But llm_policy renders only the first PROMPT_RENDER_WINDOW (12k)
# chars of the latest output, so a >12k full return is head-cut at render and an
# answer past char 12k silently vanishes. Narrow full-return to <=render-window;
# above it, run the IDF scorer so the answer line is surfaced INTO the window.

def _mk_direct_fetch_payload(n_lines: int, answer: str) -> str:
    filler = "\n".join(f"navigation link item {i}" for i in range(n_lines))
    return filler + "\n" + answer


def test_static_data_query_scores_when_over_render_window_with_query():
    answer = "The latest stable version is 9.9.9 released 2026"
    data = _mk_direct_fetch_payload(900, answer)          # ~22k: >12k render window, <40k old max
    assert PROMPT_RENDER_WINDOW < len(data) < 40000
    ex = ActionExecutor(None)
    meta = {"app_data": data, "app_data_type": "direct_fetch"}
    result = ex._static_data_query(meta, {"query": "latest stable version"})
    assert result["success"]
    # NOT the full-page dump (which the old code returned for <=40k):
    assert result.get("data") != data
    assert "full page content" not in result.get("details", "")
    # the answer was surfaced into the scored matches (within the render window):
    assert "9.9.9" in json.dumps(result), "over-window answer was not surfaced by the scorer"


def test_static_data_query_full_returns_under_render_window_with_query():
    data = "Home page\nItem SKU-1 price: $12.34\nFooter links"   # well under 12k
    assert len(data) <= PROMPT_RENDER_WINDOW
    ex = ActionExecutor(None)
    meta = {"app_data": data, "app_data_type": "direct_fetch"}
    result = ex._static_data_query(meta, {"query": "price"})
    assert result["success"]
    # Fits the render window -> full page returned so the model reads once and
    # answers (the C4/C7/C8 read-once behavior is preserved for small pages).
    assert result.get("data") == data
    assert "full page content" in result["details"]


# --- WS4b: read_web_page failure suggests navigate when a browser is live ----

@pytest.mark.asyncio
async def test_web_read_failure_suggests_navigate_when_browser_present():
    from unittest.mock import AsyncMock, MagicMock
    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()
    ladder = MagicMock()
    ladder.fetch_document = AsyncMock(return_value=None)  # -> empty -> failure branch
    sdk._get_fetch_ladder = MagicMock(return_value=ladder)
    enclave = MagicMock()
    enclave.page = MagicMock()
    sdk.kernel.sessions["s"] = {"session_id": "s", "enclave": enclave}

    res = await sdk.executor._web_read({"url": "https://spa.example"}, "s")

    assert res["success"] is False
    assert "navigate" in res["error"].lower(), "no navigate recovery hint despite a live browser"


@pytest.mark.asyncio
async def test_web_read_failure_no_navigate_hint_when_browserless():
    from unittest.mock import AsyncMock, MagicMock
    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()
    ladder = MagicMock()
    ladder.fetch_document = AsyncMock(return_value=None)
    sdk._get_fetch_ladder = MagicMock(return_value=ladder)
    sdk.kernel.sessions["s"] = {"session_id": "s"}  # no enclave (structured session)

    res = await sdk.executor._web_read({"url": "https://x.example"}, "s")

    assert res["success"] is False
    assert "navigate" not in res["error"].lower()


# ---------------------------------------------------------------------------
# P2.4: _type must not report success when the fill silently failed
# ---------------------------------------------------------------------------


class _FakeElement:
    """A resolvable element whose fill will be made to fail."""

    async def evaluate(self, _script):
        return "INPUT"


class _FakeLocator:
    def __init__(self, element):
        self._element = element

    def first(self):
        return self._element


class _FakePage:
    url = "https://example.test/form"

    def __init__(self, element):
        self._element = element

    async def query_selector(self, _sel):
        return self._element

    async def wait_for_selector(self, *a, **kw):
        return self._element

    def locator(self, *a, **kw):
        return _FakeLocator(self._element)

    async def evaluate(self, *a, **kw):
        return []


class _FakeCamouflage:
    async def adaptive_locate(self, *a, **kw):
        return None

    async def human_type(self, *a, **kw):
        return None


@pytest.mark.asyncio
async def test_type_reports_failure_when_the_fill_does_not_take(monkeypatch):
    """`_type` resolved the field, called `_fill_resolved_element`, then IGNORED
    its boolean return and unconditionally reported ``success: True``.

    `_fill_resolved_element` is documented as "Returns True on success. Never
    raises" -- so a select_option/human_type that silently failed was reported to
    the agent loop as a completed type. That is how a form-fill can "succeed"
    having typed nothing, and it matches the live F-02 signature: across both live
    boards, C17d and C10 executed only ``click_*`` tools and never typed, yet the
    loop had no failure to react to. `_submit_form` already checks this return;
    `_type` did not."""
    element = _FakeElement()
    executor = ActionExecutor(sdk=None)
    page = _FakePage(element)

    async def fill_fails(self, el, value, camouflage, **_kwargs):
        return False

    monkeypatch.setattr(ActionExecutor, "_fill_resolved_element", fill_fails)

    meta = {
        "target_name": "Email address",
        "role": "textbox",
        "_camouflage": _FakeCamouflage(),
    }
    result = await executor._type(page, meta, {"value": "a@b.test"}, "s1")

    assert result.get("success") is not True, (
        "a fill that returned False was reported as a successful type"
    )
    assert "email address" in str(result.get("error", "")).lower() or result.get("error"), (
        "a failed type must carry an error the agent loop can act on"
    )


@pytest.mark.asyncio
async def test_submit_form_reports_partial_field_resolution_as_failure(monkeypatch):
    """One filled field must not make a multi-field form look complete."""
    executor = ActionExecutor(sdk=None)
    page = _FakePage(_FakeElement())

    async def resolve(_page, target, _role, _camouflage):
        return _FakeElement() if target == "Email" else None

    async def fill_ok(_element, _value, _camouflage, **_kwargs):
        return True

    async def submit_click(*_args, **_kwargs):
        return True

    monkeypatch.setattr(executor, "_resolve_form_input", resolve)
    monkeypatch.setattr(executor, "_fill_resolved_element", fill_ok)
    monkeypatch.setattr(executor, "_submit_form_click", submit_click)

    result = await executor._submit_form(
        page,
        {
            "_camouflage": _FakeCamouflage(),
            "form_fields": [
                {"param": "email", "target": "Email", "role": "textbox"},
                {"param": "state", "target": "State", "role": "combobox"},
            ],
        },
        {"email": "dev@example.com", "state": "California"},
        "s1",
    )

    assert result["success"] is False
    assert result["filled_fields"] == ["email"]
    assert result["failed_fields"] == ["state"]
    assert "state" in result["error"].lower()


@pytest.mark.asyncio
async def test_fill_resolved_text_element_uses_h5_replacement_semantics():
    class _ReplaceCamouflage:
        def __init__(self):
            self.calls = []

        async def human_replace(self, element, value):
            self.calls.append((element, value))

        async def human_type(self, *_args, **_kwargs):
            raise AssertionError("ActionExecutor must replace, not append")

    executor = ActionExecutor(sdk=None)
    element = _FakeElement()
    camouflage = _ReplaceCamouflage()

    filled = await executor._fill_resolved_element(element, "60000", camouflage)

    assert filled is True
    assert camouflage.calls == [(element, "60000")]


# ---------------------------------------------------------------------------
# P1.3: H7 challenge detection ran twice per browser step (~16s/step)
# ---------------------------------------------------------------------------


class _H7Page:
    def __init__(self, url="https://example.test/a"):
        self.url = url


class _CountingRouter:
    """Records every detect_challenge call; always reports the page clear."""

    def __init__(self):
        self.calls: list = []

    async def detect_challenge(self, page):
        self.calls.append(getattr(page, "url", None))
        return None


@pytest.mark.asyncio
async def test_pre_action_h7_check_is_skipped_when_the_same_url_was_just_cleared():
    """`_run_h7_checkpoint` runs pre_action AND post_action for every browser action,
    each bounded at 8s -- up to 16s per step, unconditionally. On an 11-step class
    that is ~176s of pure detection, and per-step wall-clock is what decides the
    interaction classes: the ones that pass run ~29-42s/step (C24 11 steps, C17a 8
    steps) while the ones that fail run 127-149s/step (C10 2 steps/253s, C13 2
    steps/298s).

    The post_action check of step N and the pre_action check of step N+1 inspect the
    SAME url when nothing navigated, so the second is redundant. Caching the CLEAR
    verdict per url skips it. Deliberately NOT skipping the post_action check --
    an in-place captcha appearing after a submit is exactly what it exists to catch,
    so every action still gets one full detection."""
    executor = ActionExecutor(sdk=None)
    router = _CountingRouter()

    class _Sdk:
        pass

    sdk = _Sdk()
    sdk.router = router
    executor.sdk = sdk

    page = _H7Page("https://example.test/a")

    ok, _ = await executor._run_h7_checkpoint("pre_action", page, "click", "s1", None)
    assert ok
    ok, _ = await executor._run_h7_checkpoint("post_action", page, "click", "s1", None)
    assert ok
    after_first_action = len(router.calls)

    # Second action, SAME url -> the pre_action check must be served from cache.
    ok, _ = await executor._run_h7_checkpoint("pre_action", page, "click", "s1", None)
    assert ok
    assert len(router.calls) == after_first_action, (
        f"pre_action re-ran detection at an already-cleared url "
        f"({len(router.calls)} calls, expected {after_first_action})"
    )

    # A url CHANGE must re-enable detection -- the cache is per-url, not a mute.
    moved = _H7Page("https://example.test/b")
    ok, _ = await executor._run_h7_checkpoint("pre_action", moved, "click", "s1", None)
    assert ok
    assert len(router.calls) == after_first_action + 1, (
        "detection did not re-run after the url changed -- the cache must never "
        "suppress a check at a NEW url"
    )


# ---------------------------------------------------------------------------
# navigate reported success on a 404 (same bug class as the _type defect)
# ---------------------------------------------------------------------------


class _NavPage:
    url = "https://books.toscrape.com/catalogue/bad_491/index.html"

    async def wait_for_load_state(self, *a, **kw):
        return None


class _NavCamouflage:
    """human_navigate now RETURNS the response so status can be checked."""

    def __init__(self, status):
        self._status = status

    async def human_navigate(self, page, url):
        if self._status is None:
            return None
        return type("R", (), {"status": self._status, "url": url})()


@pytest.mark.asyncio
async def test_navigate_reports_failure_on_an_http_error_page():
    """`_navigate` awaited human_navigate and then unconditionally returned
    {"success": True}, never inspecting the HTTP status -- so landing on a 404 was
    reported to the driver as a successful navigation.

    Live C19 proof: the driver reconstructed a book detail URL from a slug plus a
    GUESSED numeric id (`..._491/index.html`, which 404s -- the category URLs it used
    were all legitimate and page-derived). The 404 page was accepted as progress and
    its "404 Not Found nginx" body flowed into the findings as if it were content.
    Same defect class as _type reporting success without checking the fill."""
    executor = ActionExecutor(sdk=None)
    meta = {"_camouflage": _NavCamouflage(404)}
    result = await executor._navigate(
        _NavPage(), meta, {"url": _NavPage.url, "wait_for_load_state": False})
    assert result.get("success") is False, (
        "a 404 navigation was reported as success -- the driver cannot tell it "
        "landed on an error page"
    )
    assert "404" in str(result.get("error", "")), result


@pytest.mark.asyncio
async def test_navigate_succeeds_on_2xx_and_when_status_is_unknown():
    """A 2xx must pass, and an unknown status (any backend/mock that returns no
    response) must still be treated as success -- the check may never turn a working
    navigation into a failure."""
    executor = ActionExecutor(sdk=None)
    ok = await executor._navigate(
        _NavPage(), {"_camouflage": _NavCamouflage(200)},
        {"url": _NavPage.url, "wait_for_load_state": False})
    assert ok.get("success") is True, ok
    unknown = await executor._navigate(
        _NavPage(), {"_camouflage": _NavCamouflage(None)},
        {"url": _NavPage.url, "wait_for_load_state": False})
    assert unknown.get("success") is True, unknown
