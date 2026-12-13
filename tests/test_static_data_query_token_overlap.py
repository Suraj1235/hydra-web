"""A natural-language query must not return zero matches from a JSON payload.

`_search_static_data` requires the ENTIRE query string as a literal substring of a key
or value. Drivers write natural language, so the common case silently returns nothing.

Live: C5 ("What is the current UTC time, according to a public time API?") issued
`static_data_query{query: "current UTC time dateTime"}` against a payload keyed
dateTime/timeZone/date/time and got `matches: []`. The class scored dump_grep with
derive_error "inner-llm reported the answer absent on both attempts" -- honestly, since
the retrieval handed the scorer nothing. Reproduced with no network:

    'current UTC time dateTime' -> 0 matches
    'dateTime'                  -> 1  ('dateTime')
    'utc'                       -> 1  ('timeZone')
    'time'                      -> 3  ('dateTime', 'time', 'timeZone')

Every token matches; only the whole phrase doesn't.

This exact reasoning is already written 30 lines above, for the STRING payload path:
"whole-string literal-substring match, so a natural-language query ... returns NOTHING
-- and the agent then re-queries ... Return the best-matching lines (token overlap)".
The dict/JSON path never received it. This is that fix, applied to the sibling.

Deliberately two-phase: the literal whole-query pass runs FIRST and unchanged, so no
currently-passing query can change behaviour; token overlap is consulted only when the
literal pass finds nothing. Additive by construction.
"""
from __future__ import annotations

from hydra_aci.action_executor import ActionExecutor

_PAYLOAD = {
    "year": 2026, "month": 7, "day": 27, "hour": 4, "minute": 11,
    "dateTime": "2026-07-27T04:11:52.4838538",
    "date": "2026-07-27", "time": "04:11",
    "timeZone": "UTC", "dayOfWeek": "Monday", "dstActive": False,
}


def _keys(matches):
    return [m.get("key") for m in matches if isinstance(m, dict)]


def test_the_live_c5_query_finds_the_timestamp():
    matches = ActionExecutor._search_static_data(_PAYLOAD, "current UTC time dateTime")
    assert matches, "the live C5 query still returns nothing from a payload that has the answer"
    joined = " ".join(str(m.get("value") or "") for m in matches)
    assert "2026-07-27T04:11:52" in joined, (
        f"the timestamp was not among the matches: {_keys(matches)}"
    )


def test_a_multi_token_natural_language_query_matches():
    matches = ActionExecutor._search_static_data(_PAYLOAD, "what is the current time zone")
    assert matches, "a natural-language phrase matched nothing"


def test_an_exact_literal_query_is_unchanged():
    """Guard: the literal pass must run first and behave exactly as before."""
    matches = ActionExecutor._search_static_data(_PAYLOAD, "dateTime")
    assert _keys(matches) == ["dateTime"], _keys(matches)
    assert ActionExecutor._search_static_data(_PAYLOAD, "utc")[0]["key"] == "timeZone"


def test_a_genuinely_absent_term_still_returns_nothing():
    """Guard: the fallback must not manufacture matches for unrelated queries."""
    assert ActionExecutor._search_static_data(_PAYLOAD, "quarterly revenue ebitda") == []


def test_best_matches_come_first():
    """More query tokens matched => ranked higher, so the render window shows the answer."""
    matches = ActionExecutor._search_static_data(_PAYLOAD, "day of week")
    assert matches
    assert matches[0].get("key") == "dayOfWeek", _keys(matches)
