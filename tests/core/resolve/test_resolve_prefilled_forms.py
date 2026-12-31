"""A form that makes something new, filled in with the person's details, is not one that holds the current state."""

from __future__ import annotations

from datetime import date

import pytest

from hydra_aci.core.resolve.forms import Spot, form_drafts, post_forms
from hydra_aci.core.schema import OperationVerb

FORM = ("<h1>Reserve a seat</h1><form method='post' action='{action}'><input type='hidden' name='trial' "
        "value='TL-1'><label>Name <input name='name' value='Nora Keller'></label><label>Email <input name='email' "
        "value='nora@example.test'></label><button>{button}</button></form>")


def draft(button: str, action: str = "/trial/reserve") -> tuple[str, OperationVerb, tuple[str, ...]]:
    form = post_forms(FORM.format(button=button, action=action), "https://school.example/trial/TL-1")[0]
    spot = Spot(form, "https://school.example/trial/{trial_id}", slots=(("trial_id", "TL-1"),))
    made = form_drafts([spot], {}, frozenset(), date(2027, 1, 4))[0]
    return made.name, made.verb, made.binding.readback


@pytest.mark.parametrize("button", ["Reserve my seat", "Book it", "Place order", "Join the list"])
def test_a_prefilled_form_that_makes_something_new_is_not_read_back_as_its_own_state(button: str) -> None:
    name, verb, readback = draft(button)
    assert verb is not OperationVerb.UPDATE, name
    assert "https://school.example/trial/{trial_id}" not in readback, readback


def test_a_form_that_saves_what_it_holds_is_still_a_settings_form() -> None:
    name, verb, readback = draft("Save details", "/trial/contact")
    assert verb is OperationVerb.UPDATE, name
