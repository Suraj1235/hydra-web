"""The driver sees what a browserless read retrieved -- not just `read_web_page -> completed`.

`_history_output_snippet` is the ONLY channel by which a step's retrieved text
reaches the driver prompt (grep: `_snippet_text` has one caller, and it). It
read `entry["output"]`, else `entry["result"]` -- the shapes a browser action's
executor result takes. A browserless read (`_web_read`, and every served
recovery entry: the site's API, the browserless rescue, the archived copy)
records its text at the entry's TOP LEVEL under `content`.

MEASURED 2026-09-02 on a real run's results[] (linkedin.com/jobs, 10 steps):
    results[1] read_web_page content_chars=20000 -> _history_output_snippet: 0 chars
    results[3] read_web_page content_chars=13888 -> _history_output_snippet: 0 chars
So for every browserless read the driver's history line was
`step N: read_web_page -> completed` with nothing under it. The driver could
not recognise completion or compose from what it read; it re-read (that run
went to max_steps on ten reads and the ANSWER came from the composer, not the
driver), and on a walled page answered from the archive in-loop it hunted for
five more steps past 56K chars of the served page and said it could not
retrieve them. The read-loop nudge (`_READ_TOOLS`) was written against exactly
that re-read loop: the symptom of this blindness.

Now the snippet falls back to the entry's own text keys when there is neither
`output` nor `result`, through the same `_snippet_text` key list every other
channel uses, under the same limits and the same value-retaining cut.
"""
from __future__ import annotations

from hydra_aci import llm_policy as lp

GOAL = "Name one company hiring for a job titled Python Developer in India."
PAGE = (
    "1,000+ Python Developer Jobs in India\n"
    "Sign in  Join now\n" + "Jobs  People  Learning\n" * 10
    + "Python Developer\nASTIKA SOFTWARE TECHNOLOGIES PRIVATE LIMITED\nBengaluru, Karnataka, India\n2 days ago\n"
    + "Python Developer\nRehlat\nHyderabad, Telangana, India\n1 week ago\n"
)


def _read_entry(content: str) -> dict:
    # the REAL shape a read_web_page history entry has (copied from a captured run)
    return {
        "tool": "read_web_page", "step": 2, "status": "completed", "success": True, "executed": True,
        "synthetic": False, "args": {"url": "https://www.linkedin.com/jobs"}, "url": "https://www.linkedin.com/jobs",
        "content": content, "content_chars": len(content), "details": f"Read {len(content)} chars browserlessly",
        "links": [],
    }


def test_a_read_entry_renders_its_content_not_a_blank_line():
    snippet = lp._history_output_snippet(_read_entry(PAGE), limit=400, goal=GOAL)
    assert snippet, "a 700-char page read rendered as nothing"
    assert "ASTIKA" in snippet or "Rehlat" in snippet, snippet


def test_the_latest_read_gets_the_large_window():
    big = PAGE * 30
    snippet = lp._history_output_snippet(_read_entry(big), limit=lp._LATEST_OUTPUT_SNIPPET_LIMIT, goal=GOAL)
    assert len(snippet) > 400
    assert len(snippet) <= lp._LATEST_OUTPUT_SNIPPET_LIMIT + 1


def test_an_older_read_is_a_bounded_breadcrumb():
    snippet = lp._history_output_snippet(_read_entry(PAGE), limit=120, goal=GOAL)
    assert snippet and len(snippet) <= 121, snippet


def test_an_older_read_keeps_a_typed_value_over_the_chrome():
    """The value-retaining cut (5f04a89) now applies to reads too: a remembered
    read keeps the PRICE the goal seeks, not the navigation it started with."""
    page = "Wines - Shop\nSign in  Join now\n" + "Jobs  People  Learning\n" * 10 + "Cabernet Sauvignon, Napa Valley - $29.99\n"
    snippet = lp._history_output_snippet(_read_entry(page), limit=120, goal="what is the price of the Cabernet Sauvignon?")
    assert "$29.99" in snippet, snippet
    assert len(snippet) <= 121


def test_output_and_result_still_come_first():
    entry = {"tool": "click_x", "status": "success", "output": {"content": "clicked: cart has 1 item"}, "content": "SHOULD NOT WIN"}
    assert lp._history_output_snippet(entry, limit=400) == "clicked: cart has 1 item"
    entry = {"tool": "extract", "status": "success", "result": {"text": "price $19.99"}, "content": "SHOULD NOT WIN"}
    assert lp._history_output_snippet(entry, limit=400) == "price $19.99"


def test_a_served_archive_entry_shows_its_banner_and_page():
    banner = "[ARCHIVED COPY. The live site refuses automated access, so this is a snapshot captured 2026-07-20.] "
    entry = _read_entry(banner + "Cabernet Sauvignon Napa Valley $29.99\nMerlot Sonoma $19.99\n" * 20)
    snippet = lp._history_output_snippet(entry, limit=lp._LATEST_OUTPUT_SNIPPET_LIMIT, goal="give the first three wines listed")
    assert "Cabernet" in snippet


def test_an_entry_with_no_text_at_all_still_renders_nothing():
    assert lp._history_output_snippet({"tool": "navigate", "status": "failed", "success": False, "error": "HTTP 403"}, limit=400) == ""
