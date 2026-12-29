"""A month the person named may be written the way a site spells it."""

from __future__ import annotations

from datetime import date

from hydra_aci.core.plan.decide_bridge import read_goal


def test_a_named_month_is_said_as_year_and_month() -> None:
    facts = read_goal("What was my bill for November 2026?", date(2027, 1, 11))

    assert facts.says("2026-11")
    assert not facts.says("2026-10") and not facts.says("2025-11")


def test_a_number_is_said_however_it_is_padded() -> None:
    facts = read_goal("Book the Lakeside room from 09:00 for 3 hours.", date(2027, 1, 11))

    assert facts.says(9) and facts.says(3)
    assert not facts.says(10)
