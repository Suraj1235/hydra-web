"""A validation stamp that ignores the schema is a claim, not a check.

MEASURED, offline, against the shipped validator:

    enum     errors=[]                                   <- 'zzz' against enum ['a','b']
    pattern  errors=[]                                   <- 'nope' against '^[0-9]+$'
    minimum  errors=[]                                   <- -5 against minimum 10
    type     errors=["k: expected type 'number', got str"]

Only `type` is enforced. `_validate_json_schema` (data/extract_validate.py:71)
walks `type`/`properties`/`required`/`items` and silently ignores every value
constraint the caller declared -- so a caller who says
`{"status": {"enum": ["in_stock", "out_of_stock"]}}` and receives `"zzz"` is
told the data conforms to a schema it violates.

WHY IT MATTERS HERE RATHER THAN BEING A NICETY. The errors are not decoration:
`sdk.py:4588-4600` consumes them as a CORRECTION LOOP -- `validate_against_schema`
-> `should_retry` -> `coerce_to_schema`, and failing that, the model is
re-prompted with the errors themselves ("Your previous answer failed schema
validation with these problems: ..."). An unenforced constraint does not merely
fail to complain; it withholds the feedback that would have fixed the answer.

⚠ THE OTHER HALF OF Z11 IS ALREADY CLOSED and must stay closed. `coerce_to_schema`
no longer fills defaults -- measured: a payload missing `price` comes back
missing `price`, not `price: 0.0` (`e68fac0`). Enforcing constraints must not
reintroduce invention: a value that violates its constraint is an ERROR to be
reported, never a value to be replaced with a conforming guess.
"""

from __future__ import annotations

from hydra_aci.data.extract_validate import _validate_json_schema


def _obj(prop_schema: dict) -> dict:
    return {"type": "object", "properties": {"k": prop_schema}}


def test_a_value_outside_its_enum_is_an_error() -> None:
    """THE DEFECT: the caller declared the only permitted values."""
    errors = _validate_json_schema({"k": "zzz"}, _obj({"type": "string", "enum": ["a", "b"]}))

    assert errors, "a value outside the declared enum validated cleanly"
    assert any("enum" in e.lower() or "zzz" in e for e in errors), errors


def test_a_value_matching_its_enum_still_validates() -> None:
    for good in ("a", "b"):
        assert not _validate_json_schema(
            {"k": good}, _obj({"type": "string", "enum": ["a", "b"]})
        )


def test_a_string_that_fails_its_pattern_is_an_error() -> None:
    errors = _validate_json_schema(
        {"k": "nope"}, _obj({"type": "string", "pattern": r"^[0-9]+$"})
    )

    assert errors, "a value violating its pattern validated cleanly"


def test_a_string_matching_its_pattern_still_validates() -> None:
    assert not _validate_json_schema(
        {"k": "12345"}, _obj({"type": "string", "pattern": r"^[0-9]+$"})
    )


def test_a_number_below_its_minimum_is_an_error() -> None:
    assert _validate_json_schema({"k": -5}, _obj({"type": "number", "minimum": 10}))


def test_a_number_above_its_maximum_is_an_error() -> None:
    assert _validate_json_schema({"k": 99}, _obj({"type": "number", "maximum": 10}))


def test_a_number_inside_its_bounds_still_validates() -> None:
    assert not _validate_json_schema(
        {"k": 10}, _obj({"type": "number", "minimum": 10, "maximum": 10})
    )


def test_string_length_bounds_are_enforced() -> None:
    assert _validate_json_schema({"k": ""}, _obj({"type": "string", "minLength": 1}))
    assert _validate_json_schema({"k": "toolong"}, _obj({"type": "string", "maxLength": 3}))
    assert not _validate_json_schema({"k": "ok"}, _obj({"type": "string", "maxLength": 3}))


def test_a_broken_pattern_does_not_crash_the_validator() -> None:
    """THE BOUND. A schema is caller-supplied data; an unparseable regex must
    not take down the extraction path. An uncheckable constraint is skipped, not
    escalated -- refusing here would turn a bad schema into a failed run."""
    assert not _validate_json_schema({"k": "anything"}, _obj({"type": "string", "pattern": "["}))


def test_constraints_are_skipped_when_the_type_is_wrong() -> None:
    """A type error is already reported; adding a bogus second complaint about a
    minimum on a string would make the retry prompt harder to act on, and this
    path feeds those errors straight back to the model."""
    errors = _validate_json_schema({"k": "abc"}, _obj({"type": "number", "minimum": 10}))

    assert len(errors) == 1, errors
    assert "type" in errors[0].lower()


def test_a_schema_without_constraints_behaves_exactly_as_before() -> None:
    """The overwhelming majority of schemas declare none of these keywords, and
    they must be untouched."""
    schema = {
        "type": "object",
        "properties": {"title": {"type": "string"}, "price": {"type": "number"}},
        "required": ["title"],
    }
    assert not _validate_json_schema({"title": "A Light in the Attic", "price": 51.77}, schema)
    assert _validate_json_schema({"price": 51.77}, schema)


def test_enforcement_never_invents_a_conforming_value() -> None:
    """⚠ Z11's OTHER HALF MUST STAY CLOSED. `coerce_to_schema` stopped filling
    defaults in `e68fac0`; a constraint violation is an ERROR to report, never a
    value to replace with a conforming guess."""
    from hydra_aci.data.extract_validate import coerce_to_schema

    schema = _obj({"type": "string", "enum": ["a", "b"]})
    out = coerce_to_schema({"k": "zzz"}, schema)

    assert out.get("k") != "a", "the validator invented a conforming value"
