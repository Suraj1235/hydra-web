"""
tests/test_data_extract_validate.py — tests for
``hydra_aci.data.extract_validate``.
"""

from __future__ import annotations



def test_validate_against_pydantic_schema_ok():
    from pydantic import BaseModel
    from hydra_aci.data.extract_validate import validate_against_schema

    class Product(BaseModel):
        name: str
        price: float

    ok, errors = validate_against_schema({"name": "Widget", "price": 9.99}, Product)
    assert ok is True
    assert errors == []


def test_validate_against_pydantic_schema_reports_missing_field():
    from pydantic import BaseModel
    from hydra_aci.data.extract_validate import validate_against_schema

    class Product(BaseModel):
        name: str
        price: float

    ok, errors = validate_against_schema({"name": "Widget"}, Product)
    assert ok is False
    assert any("price" in e for e in errors)


def test_validate_against_json_schema_dict_ok():
    from hydra_aci.data.extract_validate import validate_against_schema

    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
        "required": ["name", "price"],
    }
    ok, errors = validate_against_schema({"name": "Widget", "price": 9.99}, schema)
    assert ok is True
    assert errors == []


def test_validate_against_json_schema_dict_reports_type_mismatch():
    from hydra_aci.data.extract_validate import validate_against_schema

    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
        "required": ["name", "price"],
    }
    ok, errors = validate_against_schema({"name": "Widget", "price": "not-a-number"}, schema)
    assert ok is False
    assert errors
    assert any("price" in e for e in errors)


def test_validate_against_json_schema_nested_object_and_array():
    from hydra_aci.data.extract_validate import validate_against_schema

    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
                    "required": ["name", "price"],
                },
            }
        },
        "required": ["items"],
    }
    ok, errors = validate_against_schema(
        {"items": [{"name": "Widget", "price": 9.99}, {"name": "Gadget"}]}, schema
    )
    assert ok is False
    assert any("price" in e for e in errors)

    ok2, errors2 = validate_against_schema(
        {"items": [{"name": "Widget", "price": 9.99}]}, schema
    )
    assert ok2 is True
    assert errors2 == []


def test_coerce_to_schema_json_schema_stringified_number():
    from hydra_aci.data.extract_validate import coerce_to_schema

    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
        "required": ["name", "price"],
    }
    coerced = coerce_to_schema({"name": "Widget", "price": "9.99"}, schema)
    assert coerced["price"] == 9.99
    assert isinstance(coerced["price"], float)
    assert coerced["name"] == "Widget"


def test_coerce_to_schema_pydantic_model():
    from pydantic import BaseModel
    from hydra_aci.data.extract_validate import coerce_to_schema, validate_against_schema

    class Product(BaseModel):
        name: str
        price: float

    coerced = coerce_to_schema({"name": "Widget", "price": "9.99"}, Product)
    ok, errors = validate_against_schema(coerced, Product)
    assert ok is True
    assert errors == []


def test_should_retry_true_on_errors_false_when_clean():
    from hydra_aci.data.extract_validate import should_retry

    assert should_retry(["price: required field missing"]) is True
    assert should_retry([]) is False
