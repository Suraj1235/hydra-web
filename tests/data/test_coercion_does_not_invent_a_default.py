"""Coercing a payload must not invent the fields the page never had.

Z11 of Wave Zero. `coerce_to_schema`'s Pydantic branch is
`schema.model_validate(value).model_dump()` (extract_validate.py:217).
`model_dump()` emits EVERY field, so a model default materialises into the
result as though the page had supplied it. MEASURED:

    coerce_to_schema({"name": "Widget A"}, Product)   # Product.price: float = 0.0
        -> {"name": "Widget A", "price": 0.0}         # a FREE product

That is fabrication with a validation stamp, and the caller makes it worse by
design (sdk.py:4372): coercion is used to RESCUE a payload that already failed
validation --

    ok, errors = validate_against_schema(extracted, schema)
    if not ok and should_retry(errors):
        coerced = coerce_to_schema(extracted, schema)
        if validate_against_schema(coerced, schema)[0]:
            extracted = coerced

-- so "required field missing" was converted into a defaulted value that then
passed. Not filling defaults makes that branch fail, which drops the run into
the retry-then-honest-partial path the same code block already documents:
"an unresolved mismatch after the retry is an honest partial ..., never a
fabricated pass."

`model_dump(exclude_unset=True)` is the named Pydantic mechanism for "only what
was actually supplied", so this reuses it rather than hand-filtering keys.

⚠ THE DICT BRANCH WAS ALREADY CORRECT (`if key not in coerced: continue`,
:196) and is deliberately untouched -- the defect is Pydantic-only.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel

from hydra_aci.data.extract_validate import coerce_to_schema


class Product(BaseModel):
    name: str
    price: float = 0.0
    currency: str = "USD"
    note: Optional[str] = None


def test_a_missing_field_is_not_invented() -> None:
    """THE DEFECT: a price the page never carried came back as 0.0."""
    out = coerce_to_schema({"name": "Widget A"}, Product)
    assert out == {"name": "Widget A"}, out


def test_no_default_of_any_kind_is_materialised() -> None:
    out = coerce_to_schema({"name": "Widget A"}, Product)
    for invented in ("price", "currency", "note"):
        assert invented not in out, (invented, out)


def test_type_coercion_still_works() -> None:
    """THE BOUND, and the whole reason this function exists: turning a
    stringified "9.99" into 9.99 is the capability."""
    out = coerce_to_schema({"name": "Widget A", "price": "9.99"}, Product)
    assert out["price"] == 9.99
    assert isinstance(out["price"], float)


def test_a_supplied_value_equal_to_the_default_is_kept() -> None:
    """A page that genuinely says 0.0 is DATA, not an invented default. The two
    must not be conflated -- that is the whole distinction being drawn."""
    out = coerce_to_schema({"name": "Free sample", "price": 0.0}, Product)
    assert out["price"] == 0.0


def test_a_complete_payload_is_unchanged() -> None:
    payload = {"name": "Widget A", "price": 1.5, "currency": "EUR", "note": "x"}
    assert coerce_to_schema(payload, Product) == payload


def test_an_uncoercible_payload_is_returned_as_is() -> None:
    """Never raises -- pre-existing contract."""
    assert coerce_to_schema({"name": object()}, Product) is not None


def test_the_dict_schema_branch_is_untouched() -> None:
    """It already refused to invent; pinning that so this change cannot
    accidentally widen to the other branch."""
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
    }
    assert coerce_to_schema({"name": "Widget A"}, schema) == {"name": "Widget A"}
    assert coerce_to_schema({"name": "W", "price": "9.99"}, schema) == {"name": "W", "price": 9.99}
