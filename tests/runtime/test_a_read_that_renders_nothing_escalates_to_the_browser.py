"""When browserless reads keep returning nothing, open the browser.

LIVE (2026-08-03), capability axis R14. The browser promotion now EXISTS -- a
structured session offers `navigate` and acquiring a browser is proven working:

    browser_launched at mount : False
    navigate offered          : True
    navigate status           : completed | success: True
    live page after promote   : True

...and the run still failed with `browser=False`. The driver never chose it. It
paginated through github's release list, every page returned the same 9,134-char
JS-only shell, and it kept reading rather than opening the door it was offered.

That is the same shape the pagination advance already resolved: telling a model
what to do next does not make it do it, so the guard does it deterministically.
`_next_page_url` steers a stuck read to the next page; nothing steered a stuck
read to a BROWSER, which is the only thing that can help when the page is
JS-rendered.

The signal is unambiguous and already exists -- `_web_read` returns
"no readable content for <url>" for exactly this case (blocked, robots-disallowed,
or a JS-only page the browserless path could not render). One such read is
ordinary; a run that has collected several has proven the browserless path cannot
serve this goal.

General: any JS-rendered site, not github. Bounded: fires once per run (the
session only needs promoting once) and only when a browser is not already open.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.sdk import HydraSDK

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


def _empty_read(url: str) -> dict:
    return {
        "tool": "read_web_page",
        "success": False,
        "status": "failed",
        "args": {"url": url},
        "error": (
            f"read_web_page: no readable content for {url} (blocked, "
            "robots-disallowed, or a JS-only page the browserless path could "
            "not render)"
        ),
    }


def _good_read(url: str) -> dict:
    return {
        "tool": "read_web_page",
        "success": True,
        "args": {"url": url},
        "output": {"data": "plenty of real content here"},
    }


GH = "https://github.com/pallets/flask/releases"


def test_repeated_unrenderable_reads_name_a_url_to_open():
    history = [
        _empty_read(GH + "?page=5"),
        _empty_read(GH + "?page=6"),
    ]
    assert orch._url_needing_a_browser(history) == GH + "?page=6", (
        "several reads proved the browserless path cannot render this page and "
        "nothing steered the run to the browser it already had available"
    )


def test_one_failed_read_is_not_enough():
    """A single miss is ordinary -- do not spend a browser launch on it."""
    assert orch._url_needing_a_browser([_empty_read(GH)]) is None


def test_a_run_that_is_reading_fine_is_untouched():
    history = [_good_read(GH), _good_read(GH + "?page=2"), _good_read(GH + "?page=3")]
    assert orch._url_needing_a_browser(history) is None


def test_an_unrelated_failure_does_not_count():
    """Only the unrenderable signal, not any failed step."""
    history = [
        {"tool": "read_web_page", "success": False, "args": {"url": GH},
         "error": "read_web_page failed for X: HTTP 429"},
        {"tool": "read_web_page", "success": False, "args": {"url": GH + "?page=2"},
         "error": "read_web_page failed for X: HTTP 429"},
    ]
    assert orch._url_needing_a_browser(history) is None


def test_it_picks_the_most_recent_unrenderable_url():
    history = [
        _empty_read("https://a.example/x"),
        _good_read("https://b.example/y"),
        _empty_read("https://c.example/z"),
    ]
    assert orch._url_needing_a_browser(history) == "https://c.example/z"


@pytest.mark.parametrize("history", [[], None])
def test_empty_history_is_safe(history):
    assert orch._url_needing_a_browser(history) is None


# --- the signal that actually bit -------------------------------------------
# MEASURED: github served pages 5,6,7,8 of a release list as the SAME 9,134-char
# JS-only shell. Those reads SUCCEED -- non-empty content -- so the "no readable
# content" marker never fires, and the first version of this escalation never
# triggered live. Distinct urls answering with identical bytes is the signal.

_SHELL = "GitHub nav chrome and script tags, " * 40  # >500 chars, no real data


def _shell_read(url: str) -> dict:
    return {
        "tool": "read_web_page",
        "success": True,
        "args": {"url": url},
        "output": {"data": _SHELL},
    }


def test_distinct_urls_returning_identical_bytes_escalate():
    history = [_shell_read(GH + "?page=5"), _shell_read(GH + "?page=6")]
    assert orch._url_needing_a_browser(history) == GH + "?page=6", (
        "two different urls returned byte-identical content -- the browserless "
        "path is not serving those pages, and nothing escalated"
    )


def test_the_same_url_read_twice_is_not_the_signal():
    """Re-reading ONE url is the repeated-read guard's job, not this one."""
    assert orch._url_needing_a_browser([_shell_read(GH), _shell_read(GH)]) is None


def test_distinct_urls_with_distinct_content_are_fine():
    history = [
        {"tool": "read_web_page", "success": True, "args": {"url": GH + "?page=1"},
         "output": {"data": "release 3.1.3 " * 60}},
        {"tool": "read_web_page", "success": True, "args": {"url": GH + "?page=2"},
         "output": {"data": "release 2.0.1 " * 60}},
    ]
    assert orch._url_needing_a_browser(history) is None


def test_short_identical_payloads_do_not_count():
    """An empty result or a one-line error is not evidence of a rendering wall."""
    history = [
        {"tool": "read_web_page", "success": True, "args": {"url": "https://a.example/1"},
         "output": {"data": "{}"}},
        {"tool": "read_web_page", "success": True, "args": {"url": "https://a.example/2"},
         "output": {"data": "{}"}},
    ]
    assert orch._url_needing_a_browser(history) is None


# --- placement: the escalation must not live inside the repeated-read guard ---
# The first version nested this check inside the repeated-read guard, which only
# fires when the driver proposes the SAME call twice. The run it exists for
# varies its url every turn (?page=2, ?page=3, ...) -> distinct signatures -> the
# guard never reaches its threshold, so the escalation was unreachable BY
# CONSTRUCTION and never fired live. This pins the loop-level behaviour.

def _mounted(session_id: str) -> dict:
    return {
        "session_id": session_id,
        "tools": [{
            "name": "read_web_page",
            "description": "reads any url",
            "parameters": {"type": "object", "properties": {"url": {"type": "string"}}},
            "meta": {"action": "web_read", "always_available": True},
        }],
        "capabilities": [],
        "browser_launched": False,
    }


@pytest.mark.asyncio
async def test_a_driver_varying_its_url_still_gets_escalated():
    """Every read returns the same shell, and every read uses a DIFFERENT url."""
    orchestrator = orch.RuntimeOrchestrator(HydraSDK())
    seen: list[str] = []

    async def call_tool(session_id, tool_name, arguments):
        url = (arguments or {}).get("url") or ""
        seen.append(f"{tool_name}:{url}")
        if tool_name == "navigate":
            return {"status": "completed", "success": True, "tool": "navigate",
                    "output": {"ok": True}, "browser_launched": True}
        return {"status": "completed", "success": True, "tool": tool_name,
                "args": {"url": url}, "output": {"data": _SHELL}}

    orchestrator.call_tool = call_tool
    turns = {"n": 0}

    def policy(goal_, tools, history):
        turns["n"] += 1
        if turns["n"] > 6:
            return ("done", {"answer": "nothing"})
        return ("read_web_page", {"url": f"{GH}?page={turns['n']}"})

    await orchestrator._agent_loop(
        "s1", _mounted("s1"), "what was the very first version released", 12, policy
    )

    assert any(step.startswith("navigate:") for step in seen), (
        "every read returned the identical shell under a different url and the "
        f"run never opened a browser: {seen}"
    )


# --- the REAL shape, measured -------------------------------------------------
# Earlier I claimed github's pages 5-8 were "byte-identical" on the basis of
# identical LENGTH alone. They are not: 9,136 chars each, THREE DIFFERENT sha256s,
# because each page prints its own ?page=N links. A raw-text fingerprint could
# never match, so the escalation could not fire on the case it was written for.
# Two pages that differ only in their own links are the same document.

_SHELL_P5 = (
    "GitHub flask Release Notes flask Tags Skip to content "
    "[next](https://github.com/pallets/flask/releases?page=6) " + "nav chrome " * 60
)
_SHELL_P6 = (
    "GitHub flask Release Notes flask Tags Skip to content "
    "[next](https://github.com/pallets/flask/releases?page=7) " + "nav chrome " * 60
)


def test_pages_differing_only_in_their_own_links_are_one_document():
    assert orch._shell_fingerprint(_SHELL_P5) == orch._shell_fingerprint(_SHELL_P6)


def test_pages_differing_in_PROSE_are_not():
    a = "Flask 3.1.3 released with fixes " * 30
    b = "Flask 0.1 released April 2010 " * 30
    assert orch._shell_fingerprint(a) != orch._shell_fingerprint(b)


def test_the_measured_github_shape_escalates():
    history = [
        {"tool": "read_web_page", "success": True,
         "args": {"url": GH + "?page=5"}, "output": {"data": _SHELL_P5}},
        {"tool": "read_web_page", "success": True,
         "args": {"url": GH + "?page=6"}, "output": {"data": _SHELL_P6}},
    ]
    assert orch._url_needing_a_browser(history) == GH + "?page=6", (
        "the real shape -- same shell, different self-links -- did not escalate"
    )
