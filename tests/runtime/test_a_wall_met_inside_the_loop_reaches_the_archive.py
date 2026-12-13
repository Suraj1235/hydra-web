"""A wall met INSIDE the agent loop reaches the archive seam, live routes first.

The archive-answers-the-walled-class seam (`_archived_copy_of`, measured: 5 of 8
walled targets served across DataDome AND Cloudflare) is reached from exactly one
place: the pre-loop branch where the TARGET's mount was refused. `_looks_walled`
is asked at two sites, both before `_agent_loop` starts. So a run that starts on
an open page and then navigates INTO a walled one gets `_challenge_block_result`
-- "try another source" -- and the archive, which answers that class, is never
consulted. W2.1 of the 2026-09-02 plan: make the seam a planned post-refusal
route wherever the refusal happens, not only at the door.

The order the mount-level seam established is absolute and is kept here:
LIVE BEATS ARCHIVED. In-loop the browser's navigate IS the last live rung for a
url (the read rung is browserless-only and hints "use navigate"), so on a
challenge the loop first tries the browserless ladder for that very url -- a
live route the driver may not have taken -- and only when that refuses too does
it serve the dated archived copy. A configured signed-in profile is a live
route the run still owes the wall (the run-level escalation after the loop), so
with one configured the seam stands aside and the challenge block is kept.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.action_executor import _challenge_block_result
from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

WALLED = "https://www.wine.com/list/wine/7155"
GOAL = "give the first three wines listed on the page"
ARCHIVED = {
    "tool": "read_web_page", "status": "success", "success": True, "executed": True,
    "synthetic": False, "args": {"url": f"http://web.archive.org/web/20260720id_/{WALLED}"},
    "content": orch_mod._ARCHIVE_BANNER.format(when=" captured 2026-07-20")
    + "Cabernet Sauvignon, Napa Valley, 92 points, $29.99. " * 60,
}


class _Doc:
    def __init__(self, markdown: str):
        self.markdown = markdown
        self.links = None
        self.metadata: dict = {}
        self.provenance = None


class _Ladder:
    def __init__(self, doc):
        self.doc = doc
        self.calls: list = []

    async def fetch_document(self, url, *, sdk, authenticated=False, skip_cache=False):
        self.calls.append(url)
        if isinstance(self.doc, Exception):
            raise self.doc
        return self.doc


def _orch(monkeypatch, *, ladder_doc, archived=ARCHIVED, profile_dir=None):
    sdk = HydraSDK()
    orch = orch_mod.RuntimeOrchestrator(sdk)
    ladder = _Ladder(ladder_doc)
    monkeypatch.setattr(sdk, "_get_fetch_ladder", lambda: ladder, raising=False)
    object.__setattr__(sdk.config, "persistent_profile_dir", profile_dir)
    archive_calls: list = []

    async def _aco(sdk_, url):
        archive_calls.append(url)
        return dict(archived) if archived else None

    monkeypatch.setattr(orch_mod, "_archived_copy_of", _aco)
    return orch, ladder, archive_calls


def _challenge() -> dict:
    return _challenge_block_result("navigate", "Cloudflare challenge on the page")


def test_the_predicate_names_the_real_challenge_block_and_nothing_else():
    assert orch_mod._is_challenge_block(_challenge()) is True
    assert orch_mod._is_challenge_block({"success": False, "error": "the upstream refused this call"}) is False
    assert orch_mod._is_challenge_block({"success": True, "content": "fine"}) is False
    assert orch_mod._is_challenge_block(None) is False


def test_a_walled_step_is_a_challenge_block_or_a_door_level_refusal():
    """MEASURED on C18 and the Stack Overflow axis: a door-level block often names
    no challenge and arrives as a plain failed navigate whose text reads
    "Navigation to ... returned HTTP 403" -- `_looks_walled` already says so for
    whole results. The in-loop seam must see that shape too, or DataDome and
    Cloudflare edges (the two vendors the archive was measured against) would
    never reach it. A 404 is missing, not blocked."""
    walled = orch_mod._is_walled_step
    assert walled(_challenge()) is True
    assert walled({"success": False, "error": f"Navigation to {WALLED} returned HTTP 403"}) is True
    assert walled({"success": False, "error": "navigation_failed: status 429 Too Many Requests"}) is True
    assert walled({"success": False, "error": "page said: Just a moment... Checking your browser"}) is True
    assert walled({"success": False, "error": f"Navigation to {WALLED} returned HTTP 404"}) is False
    assert walled({"success": False, "error": "timeout after 30s"}) is False
    assert walled({"success": True, "url": WALLED}) is False


@pytest.mark.asyncio
async def test_a_plain_http_403_navigate_failure_reaches_the_archive_too(monkeypatch):
    orch, ladder, archive_calls = _orch(monkeypatch, ladder_doc=_Doc("Please enable JS and disable any ad blocker"))
    door = {"success": False, "error": f"Navigation to {WALLED} returned HTTP 403"}
    served = await orch._serve_after_in_loop_wall(door, "navigate", {"url": WALLED}, GOAL)
    assert served is not None and served["content"].startswith("[ARCHIVED COPY")
    assert archive_calls == [WALLED]


@pytest.mark.asyncio
async def test_a_challenged_navigate_is_answered_from_the_archive_when_nothing_live_serves(monkeypatch):
    orch, ladder, archive_calls = _orch(monkeypatch, ladder_doc=_Doc("Just a moment..."))
    served = await orch._serve_after_in_loop_wall(_challenge(), "navigate", {"url": WALLED}, GOAL)
    assert served is not None
    assert served["content"].startswith("[ARCHIVED COPY"), served["content"][:80]
    assert "captured 2026-07-20" in served["content"]
    assert WALLED in served["details"] and "ARCHIVED" in served["details"]
    assert ladder.calls == [WALLED], "the browserless ladder is tried FIRST -- a live route"
    assert archive_calls == [WALLED]


@pytest.mark.asyncio
async def test_live_beats_archived_when_the_browserless_read_serves(monkeypatch):
    live = "Wine list\n" + "Merlot, Sonoma, 90 points, $19.99. " * 60
    orch, ladder, archive_calls = _orch(monkeypatch, ladder_doc=_Doc(live))
    served = await orch._serve_after_in_loop_wall(_challenge(), "navigate", {"url": WALLED}, GOAL)
    assert served is not None
    assert "[ARCHIVED COPY" not in served["content"]
    assert served["content"] == live.strip()
    assert served["args"] == {"url": WALLED}
    assert archive_calls == [], "the archive must not be asked while a live route serves"


@pytest.mark.asyncio
async def test_a_refused_ladder_is_an_answer_not_a_crash(monkeypatch):
    orch, ladder, archive_calls = _orch(monkeypatch, ladder_doc=RuntimeError("HTTP 403"))
    served = await orch._serve_after_in_loop_wall(_challenge(), "navigate", {"url": WALLED}, GOAL)
    assert served is not None and served["content"].startswith("[ARCHIVED COPY")


@pytest.mark.asyncio
async def test_a_configured_signed_in_profile_keeps_the_wall_for_the_run_level_escalation(monkeypatch, tmp_path):
    orch, ladder, archive_calls = _orch(monkeypatch, ladder_doc=_Doc("Just a moment..."), profile_dir=str(tmp_path))
    served = await orch._serve_after_in_loop_wall(_challenge(), "navigate", {"url": WALLED}, GOAL)
    assert served is None
    assert ladder.calls == [] and archive_calls == []


@pytest.mark.asyncio
async def test_only_a_challenged_navigate_qualifies(monkeypatch):
    orch, ladder, archive_calls = _orch(monkeypatch, ladder_doc=_Doc("Just a moment..."))
    assert await orch._serve_after_in_loop_wall(_challenge(), "click", {"selector": "#buy"}, GOAL) is None
    plain = {"success": False, "error": "Navigation to https://x.example returned HTTP 404"}
    assert await orch._serve_after_in_loop_wall(plain, "navigate", {"url": "https://x.example"}, GOAL) is None
    assert await orch._serve_after_in_loop_wall(_challenge(), "navigate", {}, GOAL) is None
    assert archive_calls == []


@pytest.mark.asyncio
async def test_no_capture_leaves_the_challenge_block_in_place(monkeypatch):
    orch, ladder, archive_calls = _orch(monkeypatch, ladder_doc=_Doc("Just a moment..."), archived=None)
    assert await orch._serve_after_in_loop_wall(_challenge(), "navigate", {"url": WALLED}, GOAL) is None


def _mounted() -> dict:
    return {
        "session_id": "s1",
        "tools": [{
            "name": "navigate",
            "description": "open a url in the browser",
            "parameters": {"type": "object", "properties": {"url": {"type": "string"}}},
            "meta": {"action": "navigate"},
        }],
        "capabilities": [],
        "browser_launched": True,
    }


@pytest.mark.asyncio
async def test_inside_the_loop_the_driver_sees_the_archived_page_after_the_wall(monkeypatch):
    """The EFFECT, not the call: the challenge stays in the record, the served
    copy follows it, and the driver's next turn reads the snapshot."""
    orch, ladder, archive_calls = _orch(monkeypatch, ladder_doc=_Doc("Just a moment..."))

    async def call_tool(session_id, tool_name, arguments):
        assert tool_name == "navigate"
        return {"step": 1, "tool": tool_name, **_challenge()}

    orch.call_tool = call_tool
    seen: dict = {}

    def policy(goal_, tools, history):
        if not any(isinstance(h, dict) and h.get("tool") == "navigate" for h in history):
            return ("navigate", {"url": WALLED})
        seen["history"] = list(history)
        return ("done", {"answer": "Cabernet Sauvignon, Napa Valley"})

    result = await orch._agent_loop("s1", _mounted(), GOAL, 6, policy)
    hist = seen.get("history") or []
    kinds = [(h.get("tool"), bool(h.get("success"))) for h in hist if isinstance(h, dict)]
    assert ("navigate", False) in kinds, kinds
    served = [h for h in hist if isinstance(h, dict) and str(h.get("content", "")).startswith("[ARCHIVED COPY")]
    assert served, f"the driver never saw the archived copy; history kinds={kinds}"
    assert kinds.index(("navigate", False)) < hist.index(served[0])
    assert archive_calls == [WALLED]
    assert isinstance(result, dict) and result.get("status")
