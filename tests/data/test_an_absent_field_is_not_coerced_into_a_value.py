"""A null means ABSENT. Coercion must not turn it into a confident value.

MEASURED LIVE at `bfc73c7` against https://arxiv.org/pdf/1706.03762, asking for a
field the paper does not contain::

    RESULT FAIL | UnicornColour='None' | extraction_incomplete=[]
                | Encoder_ok=True | Decoder_ok=True

`UnicornColour` came back as the four-character STRING "None", and nothing said
it was missing. The two real fields extracted correctly, so this is not a broken
extraction -- it is a clean extraction with an invented value welded on.

THE CHAIN, read at sdk.py:4217-4243:

1. the prompt ends "If a field cannot be found, use null" -- so the model does
   exactly what it was told and returns ``null``;
2. `validate_against_schema` rejects that null against {"type": "string"};
3. `should_retry` sends it to `coerce_to_schema` -> `_coerce_leaf(None, "string")`
   -> ``str(None)`` -> ``"None"``;
4. the coerced object now VALIDATES, so it is accepted and returned.

The honest answer the prompt asked for is destroyed by the step meant to repair
type mismatches. Booleans are worse, because `bool(None)` is a legitimate-looking
``False``: a field the page never mentioned comes back as a confident negative.
`number`/`integer` escape only by accident -- `float(None)` raises and the except
branch returns the value unchanged.

This is the vision's named worst case: "Silent wrongness is the worst outcome
available. Serve nothing rather than garbage." Coercion exists to repair the TYPE
of a value that is present ("9.99" -> 9.99), never to manufacture presence.
"""

from __future__ import annotations

import pytest

from hydra_aci.data.extract_validate import _coerce_leaf, coerce_to_schema


class TestANullIsNeverCoercedIntoAValue:
    @pytest.mark.parametrize("json_type", ["string", "boolean", "number", "integer"])
    def test_a_null_leaf_stays_null(self, json_type: str) -> None:
        assert _coerce_leaf(None, json_type) is None

    def test_the_string_case_is_the_measured_one(self) -> None:
        # str(None) == "None" is the exact live failure.
        assert _coerce_leaf(None, "string") != "None"

    def test_the_boolean_case_does_not_invent_a_negative(self) -> None:
        # bool(None) is False, which reads as a real answer.
        assert _coerce_leaf(None, "boolean") is not False

    def test_a_missing_field_survives_a_whole_schema_coercion(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "Encoder": {"type": "string"},
                "UnicornColour": {"type": "string"},
                "IsBlue": {"type": "boolean"},
            },
        }
        out = coerce_to_schema(
            {"Encoder": "the encoder is composed", "UnicornColour": None, "IsBlue": None},
            schema,
        )
        assert out["UnicornColour"] is None
        assert out["IsBlue"] is None


class TestPresentValuesStillCoerce:
    """The repair coercion exists for must keep working -- this is the control."""

    def test_a_stringified_number_still_becomes_a_number(self) -> None:
        assert _coerce_leaf("9.99", "number") == 9.99

    def test_a_number_still_becomes_a_string(self) -> None:
        assert _coerce_leaf(9.99, "string") == "9.99"

    def test_a_string_still_becomes_a_boolean(self) -> None:
        assert _coerce_leaf("yes", "boolean") is True
        assert _coerce_leaf("no", "boolean") is False

    def test_an_empty_string_is_a_present_value_not_an_absence(self) -> None:
        # "" is something the page actually said. Only None means absent.
        assert _coerce_leaf("", "string") == ""
