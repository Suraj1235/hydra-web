"""Dates a goal states, and the periods they mean."""

from __future__ import annotations

from datetime import date

import pytest

from hydra_aci.core.decide.dates import find_dates


@pytest.mark.parametrize(("goal", "start", "end"), [
    ("I'm away the week of 18 January.", "2027-01-18", "2027-01-24"),
    ("Move it to the week of 20 January.", "2027-01-18", "2027-01-24"),
    ("Cancel the week starting Monday 25 January.", "2027-01-25", "2027-01-31"),
    ("A week of work on 20 January.", "2027-01-20", None),
])
def test_the_week_of_a_date_is_the_whole_week(goal: str, start: str, end: str | None) -> None:
    [mention] = find_dates(goal, date(2027, 1, 4))
    assert (mention.value.isoformat(), mention.end_value and mention.end_value.isoformat()) == (start, end)


def test_a_colon_after_the_day_does_not_hide_a_date() -> None:
    today = date(2027, 1, 4)
    assert [m.value.isoformat() for m in find_dates("Tue Jan 12: CHF 29.00", today)] == ["2027-01-12"]
    assert [m.text for m in find_dates("Boarding Jan 12:30", today)] == []
