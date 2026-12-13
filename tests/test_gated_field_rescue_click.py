"""A field gated by an editing control should be unlocked, not merely described.

C15 (Wikipedia sandbox edit) fails because a "Start editing" control gates the wikitext
textarea: `type` runs, the value never reaches the field, and the postcondition fails
("expected_length 370, actual_length 333, element_found true").

c4d4da5 made that failure legible -- the error now names the clickable controls that could
enable the field. Measured afterwards: C15 stayed at 1/3, and `rescue_click=False` in ALL
THREE runs. The driver receives the hint and does not act on it. Informing a model that a
deterministic recovery exists is not the same as performing it.

So perform it: on a failed field write, if a control whose label matches an
editing-ENABLER vocabulary is present, click that control and retry the write once.

Deliberately narrow, because clicking an arbitrary control on a page mid-run is exactly
how an agent causes damage:
  * only on the postcondition-FAILURE path, where the value provably did not land;
  * only controls matching an enabler vocabulary (edit / enable / unlock / start writing) --
    never "Submit", "Delete", "Buy", "Publish", or an arbitrary button;
  * exactly ONE rescue attempt per call, so no loop;
  * a page with no enabler behaves EXACTLY as before, hint and all.
"""
from __future__ import annotations

from hydra_aci.action_executor import ActionExecutor


def test_enabler_vocabulary_matches_editing_controls():
    assert ActionExecutor._is_field_enabler("Start editing")
    assert ActionExecutor._is_field_enabler("Edit")
    assert ActionExecutor._is_field_enabler("Enable editing")
    assert ActionExecutor._is_field_enabler("Click to edit")
    assert ActionExecutor._is_field_enabler("Unlock")


def test_enabler_vocabulary_refuses_destructive_and_submitting_controls():
    """The blast radius guard: a rescue click must never fire a real action."""
    for label in (
        "Submit", "Publish changes", "Delete page", "Buy now", "Place order",
        "Confirm payment", "Save and continue", "Show preview", "Log out",
    ):
        assert not ActionExecutor._is_field_enabler(label), label


def test_an_empty_or_odd_label_is_not_an_enabler():
    for label in ("", "   ", None, 12345):
        assert not ActionExecutor._is_field_enabler(label)
