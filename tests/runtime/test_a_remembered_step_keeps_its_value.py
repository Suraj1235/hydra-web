"""A step that retrieved the answer is remembered as navigation chrome.

`_history_output_snippet` (`llm_policy.py:443`) truncates from the START:
`text[:limit]`, with `_HISTORY_OUTPUT_SNIPPET_LIMIT = 400` for every step except
the most recent. A page's first 400 characters are almost always its header and
nav, so the value the step actually retrieved is the part that gets cut.

MEASURED on a realistic payload -- 849 chars carrying a price, a UPC and an
availability line:

    snippet chars    : 401
    contains the PRICE: False
    contains the UPC  : False
    snippet head      : 'Books to Scrape Home | Books | Poetry * Nav category 0
                         * Nav category 1 * Nav category 2 ...'

Forty lines of nav categories, and not one of the three values. So one step
later the run has forgotten the price it already holds, and the only way to
recover it is to read the same page again -- the mechanical cause of the
re-reading loops this project keeps measuring.

THE OWNER ALREADY EXISTS. `text_scoring.retain_value_lines(lines, goal)` returns
one verbatim line per value TYPE the goal implies, and the goal is already in
scope at the only call site: `_build_prompt(goal, tools, history)` passes
`history` straight to this function at `llm_policy.py:600`. Nothing needs to be
plumbed; the snippet just never asked what the run was looking for.

⚠ LINE STRUCTURE MUST SURVIVE LONG ENOUGH TO BE USED. The existing code collapses
whitespace FIRST (`" ".join(text.split())`), which destroys the newlines
`split_lines` needs. Retention has to happen on the raw text and the collapse
after, or the owner is handed a single line and can retain nothing.

BOUNDS: a payload already under the limit is returned exactly as today; the
result never exceeds the limit; and a payload with no recognisable values falls
back to today's head-truncation rather than to nothing -- a breadcrumb of chrome
beats an empty step.
"""

from __future__ import annotations

from hydra_aci.llm_policy import _HISTORY_OUTPUT_SNIPPET_LIMIT, _history_output_snippet

_NL = chr(10)

_DUMP = _NL.join(
    ["Books to Scrape", "Home | Books | Poetry"]
    + [f"* Nav category {i}" for i in range(40)]
    + [
        "Product Information",
        "UPC a897fe39b1053632",
        "Price (excl. tax) 51.77",
        "Availability In stock (22 available)",
    ]
)

_GOAL = "What is the price of this book? Reply with just the price."


def _snippet(payload, goal: str = _GOAL) -> str:
    return _history_output_snippet({"output": {"content": payload}}, goal=goal)


def test_a_remembered_step_keeps_the_value_it_retrieved() -> None:
    """THE DEFECT: 40 nav lines survived and the price did not."""
    snippet = _snippet(_DUMP)

    assert "51.77" in snippet, snippet[:200]


def test_the_chrome_is_not_what_survives() -> None:
    """The complement, stated separately: it is not enough to contain the value
    if the budget is still spent on navigation."""
    snippet = _snippet(_DUMP)

    assert "Nav category 7" not in snippet, snippet[:200]


def test_a_short_payload_is_untouched() -> None:
    """THE BOUND: most steps return little, and they must render exactly as
    today -- no reordering, no compression, no surprise."""
    short = "Price (excl. tax) 51.77"

    assert _snippet(short) == short


def test_the_limit_is_still_respected() -> None:
    """A remembered step is a breadcrumb, not a second working set. The whole
    point of the 400-char cut is that ten of these share one prompt."""
    snippet = _snippet(_DUMP)

    assert len(snippet) <= _HISTORY_OUTPUT_SNIPPET_LIMIT + 1, len(snippet)


def test_a_payload_with_no_values_still_leaves_a_breadcrumb() -> None:
    """THE BOUND THAT MATTERS MOST -- retaining nothing must never mean showing
    nothing. A step whose content carries no recognisable value falls back to
    exactly today's head truncation."""
    prose = _NL.join(f"Some ordinary prose line number {i} about nothing" for i in range(40))

    snippet = _snippet(prose)

    assert snippet.startswith("Some ordinary prose line number 0")
    assert len(snippet) <= _HISTORY_OUTPUT_SNIPPET_LIMIT + 1


def test_no_goal_behaves_exactly_as_before() -> None:
    """The default keeps the old contract, so any caller that does not pass a
    goal is byte-identical."""
    with_goal_absent = _history_output_snippet({"output": {"content": _DUMP}})

    assert with_goal_absent.startswith("Books to Scrape Home | Books | Poetry")


def test_an_entry_that_returned_nothing_is_still_empty() -> None:
    """⚠ MY FIRST VERSION OF THIS TEST ASSERTED SOMETHING THAT WAS NEVER TRUE.
    A payload of `{"content": ""}` renders as the JSON `{"content": ""}`, because
    `_snippet_text` falls back to dumping the whole result when no known key
    holds a non-empty value. That is pre-existing behaviour on both sides of this
    change -- the old code called the same function -- so the honest assertion is
    about an entry with no payload at all."""
    assert _history_output_snippet({}, goal=_GOAL) == ""
    assert _history_output_snippet("not a dict", goal=_GOAL) == ""
    assert _history_output_snippet({"output": None, "result": None}, goal=_GOAL) == ""
