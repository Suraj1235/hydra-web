"""Both extraction routes name the fields they could not fill.

The "silence is reported rather than filled in" rule was implemented ONLY inside
`_fields_from_text` -- the no-LLM text route. `extract()`'s LLM route answers the
same question and had no such step, so it returned a schema-shaped object that
simply omitted what it had failed to find.

MEASURED live on https://arxiv.org/pdf/1706.03762 asking for a field the paper
does not contain: ``extraction_incomplete=[]`` while `UnicornColour` carried a
fabricated value. Two routes, one question, one answer that lied by omission.

`_note_unfilled_fields` is now the single owner and both routes call it. This
file guards the owner and the property that matters: an absent field is NAMED.
"""

from __future__ import annotations

from hydra_aci.sdk import HydraSDK


class TestTheOwnerNamesWhatIsMissing:
    def test_a_none_field_is_named(self) -> None:
        out = HydraSDK._note_unfilled_fields({"a": "x", "b": None}, ["a", "b"])
        assert out["extraction_incomplete"] == ["b"]

    def test_an_absent_key_is_named(self) -> None:
        out = HydraSDK._note_unfilled_fields({"a": "x"}, ["a", "b"])
        assert out["extraction_incomplete"] == ["b"]

    def test_an_empty_string_counts_as_unfilled(self) -> None:
        out = HydraSDK._note_unfilled_fields({"a": ""}, ["a"])
        assert out["extraction_incomplete"] == ["a"]

    def test_a_fully_filled_result_carries_no_key(self) -> None:
        # The key must not appear as an empty list -- absence of the key is the
        # signal that nothing was missing.
        out = HydraSDK._note_unfilled_fields({"a": "x", "b": "y"}, ["a", "b"])
        assert "extraction_incomplete" not in out

    def test_it_preserves_the_values_it_was_given(self) -> None:
        out = HydraSDK._note_unfilled_fields({"a": "x", "b": None}, ["a", "b"])
        assert out["a"] == "x"
        assert out["b"] is None

    def test_it_names_fields_in_the_requested_order(self) -> None:
        out = HydraSDK._note_unfilled_fields({}, ["c", "a", "b"])
        assert out["extraction_incomplete"] == ["c", "a", "b"]


class TestAFalsyANSWERIsNotAnAbsence:
    """`not value` is the wrong test once the route can return non-strings.

    FOUND by a live axis that asked a boolean question of a real document: the
    model answered `false` (correctly -- the paper does not mention unicorns) and
    the result was reported as `extraction_incomplete`. That is the same
    silent-wrongness defect pointed the other way: a real answer disowned.

    The text route this rule came from only ever held strings, so `not value`
    was safe there and is not safe now.
    """

    def test_false_is_an_answer_not_an_absence(self) -> None:
        out = HydraSDK._note_unfilled_fields({"a": False}, ["a"])
        assert "extraction_incomplete" not in out

    def test_zero_is_an_answer_not_an_absence(self) -> None:
        out = HydraSDK._note_unfilled_fields({"a": 0}, ["a"])
        assert "extraction_incomplete" not in out

    def test_an_empty_list_is_an_answer(self) -> None:
        # "the page lists none of these" is a finding, not a failure to look.
        out = HydraSDK._note_unfilled_fields({"a": []}, ["a"])
        assert "extraction_incomplete" not in out

    def test_a_whitespace_only_string_is_still_an_absence(self) -> None:
        out = HydraSDK._note_unfilled_fields({"a": "   "}, ["a"])
        assert out["extraction_incomplete"] == ["a"]


class TestTheTextRouteStillUsesIt:
    """`_fields_from_text` must keep the behaviour it owned before the lift."""

    def test_a_field_the_text_does_not_state_is_named(self) -> None:
        out = HydraSDK._fields_from_text(
            "Encoder: the encoder is composed of six layers.", ["Encoder", "UnicornColour"]
        )
        assert out["UnicornColour"] is None
        assert "UnicornColour" in out["extraction_incomplete"]

    def test_a_field_the_text_does_state_is_not_named(self) -> None:
        out = HydraSDK._fields_from_text(
            "Encoder: the encoder is composed of six layers.", ["Encoder"]
        )
        assert "extraction_incomplete" not in out
