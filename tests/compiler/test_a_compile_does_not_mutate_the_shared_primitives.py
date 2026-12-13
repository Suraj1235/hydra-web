"""Compiling a page must not write into the process-wide primitive constant.

THE 100, item 81 -- the second leak found by running the whole suite in ONE
process after fixing the first.

`_CONTROL_PRIMITIVE_TOOLS` is a module-level list of dicts. `compile_schema`
does `helpers = helpers + _CONTROL_PRIMITIVE_TOOLS`, which builds a new LIST but
shares the same DICT objects, and then step 6 stamps every tool in place:

    for tool in tools:
        tool["schema_version"] = SCHEMA_VERSION

So one compile writes `schema_version` into the shared constant, for the life of
the process. `_helper_tools()` is unaffected because it builds fresh dicts per
call -- which is exactly why only the primitives leaked.

MEASURED, one call:

    json.dumps(_CONTROL_PRIMITIVE_TOOLS)  3,945 -> 4,215 chars

It is idempotent, so the growth is bounded rather than unbounded. That makes it
easy to under-rate: the damage is not size, it is that a CONSTANT is not
constant. Anything that reads it after any compile sees a different value than
the module defined, and the difference depends on whether something else ran
first.

WHERE IT SHOWED: `tests/test_drag_is_a_real_action.py::
test_the_control_primitive_budget_cannot_silently_evict_page_tools` measures the
constant against a quarter of the token budget. Pristine it is ~986 estimated
tokens against a 1,000 ceiling; stamped it is ~1,054. The test therefore passed
alone and FAILED in a whole-suite process -- the same "the partition decided the
result" disease as the egress-grant leak, in a different shared structure.

⚠ THE FIX IS THE MUTATION, NOT THE THRESHOLD. Raising the ceiling would make the
test green while leaving a shared constant that changes under you, and that
ceiling is a real budget guard: every primitive token evicts a real page tool.

⚠ THE BOUND: the stamp must still reach the RETURNED tools. This stops the
constant being written to; it does not stop the output being versioned.
"""

from __future__ import annotations

import json

from hydra_aci.heads.head4_schema import _CONTROL_PRIMITIVE_TOOLS, SchemaEngine

_EMPTY_PAGE = {"role": "WebArea", "name": "x", "children": []}


def _compile():
    return SchemaEngine().compile_schema(_EMPTY_PAGE, include_control_primitives=True)


def test_the_shared_constant_is_never_stamped() -> None:
    """THE DEFECT, asserted as an invariant rather than a before/after diff.

    A diff would pass vacuously in a process where something already stamped the
    constant; absence is true only if nothing ever writes to it."""
    _compile()

    stamped = [t.get("name") for t in _CONTROL_PRIMITIVE_TOOLS if "schema_version" in t]
    assert stamped == [], stamped


def test_a_compile_leaves_the_constant_byte_identical() -> None:
    """The direct statement: a compile is a read of this constant, not a write."""
    before = json.dumps(_CONTROL_PRIMITIVE_TOOLS, sort_keys=True)
    _compile()

    assert json.dumps(_CONTROL_PRIMITIVE_TOOLS, sort_keys=True) == before


def test_two_compiles_cannot_drift_the_constant() -> None:
    """Bounded growth is still growth. A second page must not inherit the first
    page's leftovers."""
    _compile()
    after_one = json.dumps(_CONTROL_PRIMITIVE_TOOLS, sort_keys=True)
    _compile()

    assert json.dumps(_CONTROL_PRIMITIVE_TOOLS, sort_keys=True) == after_one


def test_the_returned_primitives_are_still_versioned() -> None:
    """THE BOUND: the output must keep its stamp. Not writing to the constant is
    not the same as not versioning the tools."""
    tools = _compile()

    primitives = [
        t for t in tools if (t.get("meta") or {}).get("action") == "drag"
    ]
    assert primitives, "no control primitive reached the output at all"
    assert all(t.get("schema_version") for t in primitives), primitives


def test_the_returned_primitives_keep_their_identity() -> None:
    """Copying must not lose what makes a primitive usable."""
    tools = _compile()
    by_name = {t.get("name"): t for t in tools}

    for original in _CONTROL_PRIMITIVE_TOOLS:
        served = by_name.get(original["name"])
        assert served is not None, f"{original['name']} vanished from the output"
        assert served["description"] == original["description"]
        assert served["parameters"] == original["parameters"]
        assert (served.get("meta") or {}).get("always_available") is True
