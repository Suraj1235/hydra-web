"""The browser escalation was blind to the tool browserless runs actually use.

`_url_needing_a_browser` is the ONE escape from the repeated-read loop that
needs no visual tools: it promotes a stuck browserless run to `navigate`, a real
change of action class. All three of its signals begin:

    url = str((entry.get("args") or {}).get("url") or "")
    if not url:
        continue

MEASURED on OB10 at 8fc67b5, with a driver, 3 runs. The mount compiles exactly
two tools, `direct_fetch_data` and `read_web_page` -- both reads -- and every
escape branch declines:

    _visual_marking_available   False   3/3   (browserless mount has no visual tools)
    _next_source_to_try         None   14/14
    _url_needing_a_browser      None   14/14

and the history the gate is handed reads:

    tool=direct_fetch_data   has_url=False   carries_no_sought_value=False

**`direct_fetch_data` takes `{path, query}` and records no url**, so the gate
skips every entry and returns None no matter what the goal signal says. With no
escape available, the loop can only restate advice -- which by construction
cannot change anything, and is exactly what `corrective_turn_budget_exhausted`
is.

THIRD INSTANCE OF ONE SHAPE: a mechanism keyed on `args["url"]` while the dying
path uses a url-less tool. `a081cbd` shipped as a confirmed no-op for this, and
`_static_data_query` had to be handed `links` from the same meta in 92d0ae3 for
the same reason.

Fixed at BOTH ends, because either alone leaves the hole: the read records where
it read (`meta["app_data_url"]`, already in scope beside the `links` it already
attaches), and the readers accept a recorded url as well as an argument one.
"""
from __future__ import annotations

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.runtime.orchestrator import (
    _unread_link_from_history,
    _url_needing_a_browser,
)

TARGET = "https://fiscaldata.treasury.gov/datasets/debt-to-the-penny"
GOAL = "What is the current total U.S. national debt in dollars?"


def _query(payload, query="national debt total", app_data_type="direct_fetch"):
    executor = ActionExecutor.__new__(ActionExecutor)
    meta = {
        "action": "static_data_query",
        "app_data_type": app_data_type,
        "app_data_url": TARGET,
        "app_data": payload,
    }
    return ActionExecutor._static_data_query(executor, meta, {"query": query})


SMALL_PAGE = "# Debt to the Penny\n\nAn official website of the United States government.\n"
BIG_PAGE = SMALL_PAGE + ("Filler prose about fiscal transparency. " * 900)


def test_a_small_page_read_records_its_url():
    """THE REGRESSION -- the full-page early return is a separate exit."""
    assert _query(SMALL_PAGE).get("url") == TARGET


def test_a_large_page_read_records_its_url():
    """And so is the query/matches return; a one-branch fix would miss this."""
    result = _query(BIG_PAGE)
    assert "matches" in result or "data" in result
    assert result.get("url") == TARGET


def test_embedded_json_app_data_records_its_url_too():
    """H1 embedded app-data is served from a url as well."""
    assert _query({"debt": 1}, app_data_type="json_ld").get("url") == TARGET


def test_a_read_with_no_recorded_source_is_not_invented():
    executor = ActionExecutor.__new__(ActionExecutor)
    meta = {"action": "static_data_query", "app_data_type": "direct_fetch",
            "app_data": SMALL_PAGE}
    assert "url" not in ActionExecutor._static_data_query(executor, meta, {"query": "x"})


# ---------------------------------------------------------------------------
# The reader half. A recorded url must count exactly as an argument url does.
# ---------------------------------------------------------------------------

# Sized against the real predicate, not invented: `_read_carries_no_sought_value`
# ignores anything under `_VALUELESS_READ_MIN_CHARS` (400), and this goal's kinds
# are ['count'], so the valueless page must clear 400 chars while carrying no
# number at all. Verified against `retain_value_lines` directly: 0 retained for
# the prose, 1 once the figure is added.
VALUELESS = (
    "The Bureau of the Fiscal Service publishes information about federal "
    "borrowing. This page explains what the debt is, why it exists, and how it "
    "is reported to the public. It describes the difference between debt held "
    "by the public and intragovernmental holdings, and points readers to "
    "related datasets and explainer articles elsewhere on the site. Further "
    "sections cover the history of federal borrowing and its terminology."
)
CARRIES_VALUE = (
    VALUELESS + " The total public debt outstanding is 38,102,441,882,304.11 dollars."
)


def _entry(tool, *, args_url=None, recorded_url=None, content="", ok=True, error=""):
    entry = {"tool": tool, "args": {}, "success": ok, "content": content}
    if args_url:
        entry["args"]["url"] = args_url
    if recorded_url:
        entry["url"] = recorded_url
    if error:
        entry["error"] = error
    return entry


def test_the_browser_gate_sees_a_recorded_url():
    """THE REGRESSION -- a direct_fetch_data read was invisible to every signal."""
    history = [
        _entry("direct_fetch_data", recorded_url=TARGET, content=VALUELESS),
    ]
    assert _url_needing_a_browser(history, goal=GOAL) == TARGET


def test_an_argument_url_still_works():
    """The common path must not move."""
    history = [
        _entry("read_web_page", args_url=TARGET, content=VALUELESS),
    ]
    assert _url_needing_a_browser(history, goal=GOAL) == TARGET


def test_a_read_that_did_carry_the_value_is_not_promoted():
    """The gate exists for valueless reads; a good read must not trigger a
    browser."""
    history = [
        _entry("direct_fetch_data", recorded_url=TARGET, content=CARRIES_VALUE),
    ]
    assert _url_needing_a_browser(history, goal=GOAL) is None


def test_no_url_anywhere_is_still_no_promotion():
    assert _url_needing_a_browser(
        [_entry("direct_fetch_data", content=VALUELESS)], goal=GOAL
    ) is None
    assert _url_needing_a_browser([], goal=GOAL) is None
    assert _url_needing_a_browser(None, goal=GOAL) is None


def test_the_unread_link_finder_counts_a_recorded_url_as_read():
    """Same blindness, other reader: a page read via direct_fetch_data must not
    be offered back as the 'unread' next hop."""
    other = "https://fiscaldata.treasury.gov/datasets/other"
    history = [
        {"tool": "direct_fetch_data", "args": {}, "url": TARGET,
         "links": [TARGET, other]},
    ]
    assert _unread_link_from_history(history) == other
